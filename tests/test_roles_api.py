from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.api.roles import build_roles_app, start_roles_api

GID = 1490386720443601140
BODY = {"guild_id": str(GID), "user_id": "123456789012345678"}
AUTH = {"Authorization": "Bearer test-only"}


def role(pos):
    return SimpleNamespace(
        id=GID + pos, name=f"role-{pos}", position=pos, color="#ffffff",
        permissions=SimpleNamespace(value=8), mentionable=False, hoist=False,
        is_default=lambda: pos == 0,
    )


@pytest.fixture
async def client():
    member = SimpleNamespace(
        id=int(BODY["user_id"]), name="name", nick="Ник", display_name="Ник",
        discriminator="0", display_avatar=None, roles=[role(0), role(2), role(5)],
    )
    guild = Mock(id=GID, unavailable=False, fetch_member=AsyncMock(return_value=member))
    guild.name = "Server"
    guild.get_member.return_value = member
    bot = Mock(is_ready=True)
    bot.get_guild.return_value = guild
    async with TestClient(TestServer(build_roles_app(bot, str(GID), "test-only"))) as c:
        c.guild = guild
        c.bot = bot
        yield c


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"},
                                     {"Authorization": "Basic test-only"}])
async def test_auth_before_json(client, headers):
    response = await client.post("/api/roles", headers=headers, data="broken")
    assert response.status == 401
    client.bot.get_guild.assert_not_called()


@pytest.mark.parametrize("body", [[], {}, None, dict(BODY, user_id=True),
                                  dict(BODY, user_id=1.5), dict(BODY, user_id=2**64)])
async def test_invalid_request(client, body):
    response = await client.post("/api/roles", headers=AUTH, json=body)
    assert response.status == 400
    client.bot.get_guild.assert_not_called()


async def test_other_guild_denied_before_lookup(client):
    response = await client.post("/api/roles", headers=AUTH, json=dict(BODY, guild_id=GID+1))
    assert response.status == 403
    client.bot.get_guild.assert_not_called()


@pytest.mark.parametrize("cached", [True, False])
async def test_compatible_response(client, cached):
    if not cached:
        client.guild.get_member.return_value = None
    headers = AUTH if cached else {"X-API-Key": "test-only"}
    response = await client.post("/api/roles", headers=headers, json=BODY)
    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"
    data = await response.json()
    assert data["success"] and data["guild"]["id"] == str(GID)
    assert data["user"]["display_name"] == "Ник"
    assert data["user"]["id"] == BODY["user_id"]
    assert [(r["id"], r["name"]) for r in data["roles"]] == [
        (str(GID+5), "role-5"), (str(GID+2), "role-2")]
    assert data["roles"][0]["permissions"] == "8"
    client.bot.get_guild.assert_called_once_with(GID)
    assert client.guild.fetch_member.await_count == int(not cached)


@pytest.mark.parametrize("error,status", [
    (discord.NotFound(Mock(status=404), "missing"), 404),
    (discord.Forbidden(Mock(status=403), "denied"), 502),
    (TimeoutError(), 502),
])
async def test_discord_errors(client, error, status):
    client.guild.get_member.return_value = None
    client.guild.fetch_member.side_effect = error
    response = await client.post("/api/roles", headers=AUTH, json=BODY)
    assert response.status == status
    assert (await response.json())["success"] is False


async def test_not_ready(client):
    client.bot.is_ready = False
    response = await client.post("/api/roles", headers=AUTH, json=BODY)
    assert response.status == 503


async def test_startup(monkeypatch):
    monkeypatch.delenv("DISCORD_ROLES_API_KEY", raising=False)
    assert await start_roles_api(Mock()) is None
    monkeypatch.setenv("DISCORD_ROLES_API_KEY", "test-only")
    monkeypatch.delenv("DISCORD_ROLES_GUILD_ID", raising=False)
    with pytest.raises(ValueError):
        await start_roles_api(Mock())
    monkeypatch.setenv("DISCORD_ROLES_GUILD_ID", str(GID))
    monkeypatch.setenv("DISCORD_ROLES_API_PORT", "0")
    runner = await start_roles_api(Mock())
    try:
        assert [addr[0] for addr in runner.addresses] == ["127.0.0.1"]
    finally:
        await runner.cleanup()

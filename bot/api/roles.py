"""API сайта для одной гильдии. Внешний HTTPS завершается на прокси."""

import hmac
import os

import discord
from aiohttp import web

from bot.utils.logger import get_logger

logger = get_logger("api.roles")


def _snowflake(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    raw = str(value)
    if not (raw.isascii() and raw.isdecimal() and len(raw) <= 20):
        return None
    number = int(raw)
    return number if 0 < number < 2**64 else None


def _error(status, message):
    return web.json_response({"success": False, "error": message}, status=status)


def build_roles_app(bot, guild_id, key):
    if not key or not key.strip() or not _snowflake(guild_id):
        raise ValueError("Для API ролей нужны ключ и корректный ID сервера")
    expected = key.encode()

    async def get_roles(request):
        auth = request.headers.get("Authorization", "")
        supplied = auth[7:] if auth.startswith("Bearer ") else ""
        if not auth:
            supplied = request.headers.get("X-API-Key", "")
        if not hmac.compare_digest(supplied.encode(), expected):
            return _error(401, "Unauthorized")

        try:
            body = await request.json()
        except (ValueError, RecursionError):
            return _error(400, "Invalid JSON")
        if not isinstance(body, dict):
            return _error(400, "Expected JSON object")
        requested = _snowflake(body.get("guild_id"))
        user_id = _snowflake(body.get("user_id"))
        if not requested or not user_id:
            return _error(400, "Invalid guild_id or user_id")
        if requested != int(guild_id):
            return _error(403, "Guild not allowed")

        guild = bot.get_guild(requested)
        if not bot.is_ready() or guild is None or guild.unavailable:
            return _error(503, "Guild unavailable")
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                return _error(404, "Member not found")
            except (discord.HTTPException, TimeoutError):
                return _error(502, "Discord unavailable")

        roles = [
            {
                "id": str(role.id),
                "name": role.name,
                "color": str(role.color),
                "position": role.position,
                "permissions": str(role.permissions.value),
                "mentionable": role.mentionable,
                "hoist": role.hoist,
            }
            for role in sorted(member.roles, key=lambda r: r.position, reverse=True)
            if not role.is_default()
        ]
        return web.json_response({
            "success": True,
            "roles": roles,
            "user": {
                "id": str(member.id),
                "username": member.name,
                "discriminator": member.discriminator,
                "nick": member.nick,
                "display_name": member.display_name,
                "avatar_url": str(member.display_avatar.url) if member.display_avatar else None,
            },
            "guild": {"id": str(guild.id), "name": guild.name},
        }, headers={"Cache-Control": "no-store"})

    app = web.Application(client_max_size=4096)
    app.router.add_post("/api/roles", get_roles)
    return app


async def start_roles_api(bot):
    key = os.getenv("DISCORD_ROLES_API_KEY", "").strip()
    if not key:
        return None
    guild_id = os.getenv("DISCORD_ROLES_GUILD_ID")
    app = build_roles_app(bot, guild_id, key)
    port = int(os.getenv("DISCORD_ROLES_API_PORT", "3003"))
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", port).start()
    except Exception:
        await runner.cleanup()
        raise
    logger.info("API ролей запущен на 127.0.0.1:%s для сервера %s", port, guild_id)
    return runner

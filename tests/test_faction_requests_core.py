"""
Тесты доменной логики запросника: права, состав ролей, выдача, ник, кулдаун, эмодзи.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from bot.core import faction_requests as core
from bot.database.faction_requests import FactionSettings


def role(rid, name=None):
    r = MagicMock(spec=discord.Role)
    r.id = rid
    r.name = name or f"role{rid}"
    return r


def member(role_ids=(), admin=False, uid=1, owner_id=999):
    m = MagicMock()
    m.id = uid
    m.roles = [role(r) for r in role_ids]
    m.guild_permissions.administrator = admin
    m.guild.owner_id = owner_id
    return m


# ─────────────────────────────── Права ───────────────────────────────


def test_admin_is_manager_and_reviewer_without_settings():
    m = member(admin=True)
    assert core.is_manager(None, m) and core.is_reviewer(None, m)


def test_owner_is_manager():
    m = member(uid=5, owner_id=5)
    assert core.is_manager(None, m)


def test_roles_grant_rights():
    s = FactionSettings(guild_id=1, reviewer_role_ids=[10], manager_role_ids=[20])
    assert core.is_reviewer(s, member([10])) and not core.is_manager(s, member([10]))
    assert core.is_manager(s, member([20])) and core.is_reviewer(s, member([20]))
    assert not core.is_reviewer(s, member([30]))


def test_no_roles_configured_means_no_rights():
    s = FactionSettings(guild_id=1)
    assert not core.is_reviewer(s, member([10]))


# ─────────────────────────── Состав ролей ───────────────────────────


def test_compose_order_and_dedupe():
    ids = core.compose_preset_roles(
        base_role_id=1, department_role_id=2, group_role_id=3, preset_role_ids=[4, 2, 5, 1]
    )
    assert ids == [1, 2, 3, 4, 5]


def test_compose_skips_empty():
    assert core.compose_preset_roles(
        base_role_id=None, department_role_id=None, group_role_id=None, preset_role_ids=[7]
    ) == [7]


# ─────────────────────────── Выдача ролей ───────────────────────────


def make_guild(roles):
    g = MagicMock()
    by_id = {r.id: r for r in roles}
    g.get_role.side_effect = lambda rid: by_id.get(rid)
    g.me = MagicMock()
    g.id = 1
    return g


async def test_grant_roles_single_call_and_classification():
    r1, r2, r3 = role(1, "Base"), role(2, "High"), role(3, "Officer")
    guild = make_guild([r1, r2, r3])
    target = MagicMock()
    target.id = 50
    target.roles = [r1]  # базовая уже есть
    target.add_roles = AsyncMock()

    async def manageable(_me, r):
        return r.id != 2  # роль 2 выше бота

    with patch.object(core, "can_manage_role", side_effect=manageable):
        result = await core.grant_roles(guild, target, [1, 2, 3, 404], reason="test")

    target.add_roles.assert_awaited_once()
    assert target.add_roles.await_args.args == (r3,)
    assert result.granted == [r3]
    assert result.already_had == [r1]
    assert any("High" in f for f in result.failed)
    assert any("404" in f for f in result.failed)
    assert result.any_success


async def test_grant_roles_forbidden_moves_all_to_failed():
    r3 = role(3, "Officer")
    guild = make_guild([r3])
    target = MagicMock()
    target.roles = []
    target.add_roles = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "no"))
    with patch.object(core, "can_manage_role", AsyncMock(return_value=True)):
        result = await core.grant_roles(guild, target, [3], reason="t")
    assert not result.any_success and result.failed == ["Officer (нет прав у бота)"]


# ─────────────────────────── Ник, кулдаун ───────────────────────────


def test_build_nickname_short():
    assert core.build_nickname(" John Doe ", "jd") == "John Doe (jd)"


def test_build_nickname_truncates_ic_keeps_ooc():
    nick = core.build_nickname("Maximilian Alexander Longname", "PlayerNick")
    assert len(nick) <= 32 and nick.endswith("(PlayerNick)")


def test_build_nickname_always_within_limit():
    assert len(core.build_nickname("A", "x" * 40)) <= 32


@pytest.mark.parametrize("age,cd,expected", [
    (None, 10, 0), (0, 10, 10), (61, 10, 9), (600, 10, 0), (5, 0, 0), (599.5, 10, 1),
])
def test_cooldown(age, cd, expected):
    assert core.cooldown_remaining_minutes(age, cd) == expected


# ─────────────────────────────── Эмодзи ───────────────────────────────


def test_parse_emoji_formats():
    assert core.parse_emoji("🚔") == "🚔"
    custom = core.parse_emoji("<a:fire:123>")
    assert isinstance(custom, discord.PartialEmoji) and custom.id == 123 and custom.animated
    assert core.parse_emoji("hello") is None
    assert core.parse_emoji("") is None
    assert core.parse_emoji("123") is None  # ID без сервера не резолвится


def test_normalize_emoji():
    assert core.normalize_emoji("", None) is None
    assert core.normalize_emoji("<:x:5>", None) == "<:x:5>"
    with pytest.raises(ValueError):
        core.normalize_emoji("not-an-emoji", None)


def test_parse_role_id():
    assert core.parse_role_id("<@&42>") == 42
    assert core.parse_role_id(" 42 ") == 42
    assert core.parse_role_id("") is None
    with pytest.raises(ValueError):
        core.parse_role_id("abc")


def test_make_snapshot():
    from datetime import datetime, timezone
    user = MagicMock()
    user.display_name = "John"
    user.display_avatar.url = "https://cdn/avatar.png"
    user.created_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
    m = MagicMock()
    m.joined_at = datetime(2024, 5, 1, tzinfo=timezone.utc)
    everyone = role(1)
    everyone.is_default.return_value = True
    low, high = role(2), role(3)
    low.is_default.return_value = high.is_default.return_value = False
    m.roles = [everyone, low, high]
    snap = core.make_snapshot(user, m)
    assert snap["display_name"] == "John" and snap["avatar_url"] == "https://cdn/avatar.png"
    assert snap["role_ids"] == [3, 2]  # сверху вниз, без @everyone
    assert snap["joined_at"] == int(datetime(2024, 5, 1, tzinfo=timezone.utc).timestamp())
    assert core.make_snapshot(user, None)["role_ids"] is None


def test_sqlite_ts_and_discord_ts():
    assert core.sqlite_ts("1970-01-01 00:01:40") == 100
    assert core.sqlite_ts(None) is None and core.sqlite_ts("garbage") is None
    assert core.discord_ts(100, "R") == "<t:100:R>"
    assert core.discord_ts(None) == "неизвестно"

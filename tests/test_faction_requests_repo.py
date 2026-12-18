"""
Тесты хранилища запросника ролей фракций на настоящей SQLite (во временном файле).
"""

import pytest

from bot.database.faction_requests import DEFAULT_REJECT_REASONS, FactionRequestsRepository
from bot.database.models import initialize_database
from bot.database.operations import DatabaseOperations

G1 = 1001
G2 = 2002


@pytest.fixture
async def repo(tmp_path):
    path = str(tmp_path / "bot.db")
    await initialize_database(path)
    ops = DatabaseOperations(path)
    await ops.connect()
    yield FactionRequestsRepository(ops)
    await ops.close()


async def make_request(repo, message_id=1, guild_id=G1, user_id=500):
    await repo.create_request(
        message_id=message_id, guild_id=guild_id, channel_id=77, user_id=user_id,
        ic_nickname="John Doe", ooc_nickname="john", requested_roles="Officer",
        forum_account="forum/john", category_id=None,
        snapshot={"display_name": "John", "role_ids": [1, 2]},
    )


# ───────────────────────────── Настройки ─────────────────────────────


async def test_settings_created_with_default_reasons(repo):
    assert await repo.get_settings(G1) is None
    s = await repo.get_or_create_settings(G1)
    assert s.guild_id == G1 and s.enabled and not s.is_ready  # нет канала проверки
    reasons = await repo.list_reasons(G1)
    assert [r["reason_text"] for r in reasons] == DEFAULT_REJECT_REASONS
    # Повторный вызов не дублирует причины
    await repo.get_or_create_settings(G1)
    assert len(await repo.list_reasons(G1)) == len(DEFAULT_REJECT_REASONS)


async def test_update_settings_roundtrip_and_isolation(repo):
    s = await repo.update_settings(
        G1, review_channel_id=10, reviewer_role_ids=[1, 2], manager_role_ids=[3],
        base_role_id=4, cooldown_minutes=5, enabled=False,
    )
    assert s.review_channel_id == 10 and s.reviewer_role_ids == [1, 2]
    assert s.manager_role_ids == [3] and s.base_role_id == 4 and s.cooldown_minutes == 5
    assert not s.enabled and not s.is_ready
    assert await repo.get_settings(G2) is None


async def test_update_settings_rejects_unknown_field(repo):
    with pytest.raises(ValueError):
        await repo.update_settings(G1, updated_at="now")


# ───────────────────────────── Заявки ─────────────────────────────


async def test_finish_request_is_atomic(repo):
    await make_request(repo)
    assert await repo.finish_request(1, status="approved", finished_by=9, applied_preset_id=3)
    # Второй проверяющий не должен «переобработать» заявку
    assert not await repo.finish_request(1, status="rejected", finished_by=8, reject_reason="x")
    req = await repo.get_request(1)
    assert req["status"] == "approved" and req["finished_by"] == 9 and req["applied_preset_id"] == 3


async def test_reopen_request_returns_to_pending(repo):
    await make_request(repo)
    await repo.finish_request(1, status="approved", finished_by=9, applied_preset_id=3)
    await repo.reopen_request(1)
    req = await repo.get_request(1)
    assert req["status"] == "pending" and req["finished_by"] is None and req["applied_preset_id"] is None


async def test_pending_lookup_and_cooldown_age(repo):
    assert await repo.has_pending_request(G1, 500) is None
    assert await repo.get_last_request_age_seconds(G1, 500) is None
    await make_request(repo)
    assert await repo.has_pending_request(G1, 500) == 1
    assert await repo.has_pending_request(G2, 500) is None  # другая фракция
    age = await repo.get_last_request_age_seconds(G1, 500)
    assert age is not None and 0 <= age < 60


async def test_reminder_query_and_mark(repo):
    await make_request(repo)
    assert await repo.get_pending_for_reminder(1.0) == []  # заявка свежая
    rows = await repo.get_pending_for_reminder(0.0)
    assert [r["message_id"] for r in rows] == [1]
    await repo.mark_reminded(1)
    assert (await repo.get_request(1))["reminder_count"] == 1


async def test_mark_deleted_only_pending(repo):
    await make_request(repo, 1)
    await make_request(repo, 2)
    await repo.finish_request(2, status="approved", finished_by=9)
    await repo.mark_request_deleted(1)
    await repo.mark_request_deleted(2)
    assert (await repo.get_request(1))["status"] == "deleted"
    assert (await repo.get_request(2))["status"] == "approved"


async def test_stats(repo):
    await make_request(repo, 1)
    await make_request(repo, 2)
    await make_request(repo, 3, guild_id=G2)
    await repo.finish_request(1, status="approved", finished_by=9)
    stats = await repo.get_request_stats(G1, 30)
    assert stats["total"] == 2 and stats["approved"] == 1 and stats["pending"] == 1
    assert stats["top_reviewers"] == [(9, 1)]


# ─────────────────────────── Категории и пресеты ───────────────────────────


async def test_category_depth_limited_to_two(repo):
    root = await repo.create_category(G1, name="Patrol", parent_id=None, emoji=None,
                                      department_role_id=50, created_by=1)
    sub = await repo.create_category(G1, name="Area", parent_id=root, emoji=None,
                                     department_role_id=None, created_by=1)
    with pytest.raises(ValueError):
        await repo.create_category(G1, name="Too deep", parent_id=sub, emoji=None,
                                   department_role_id=None, created_by=1)
    # Чужая фракция не видит категорию как родителя
    with pytest.raises(ValueError):
        await repo.create_category(G2, name="X", parent_id=root, emoji=None,
                                   department_role_id=None, created_by=1)


async def test_department_role_inherited_by_subcategory(repo):
    root = await repo.create_category(G1, name="Patrol", parent_id=None, emoji=None,
                                      department_role_id=50, created_by=1)
    sub = await repo.create_category(G1, name="Area", parent_id=root, emoji=None,
                                     department_role_id=None, created_by=1)
    assert await repo.get_department_role_id(G1, root) == 50
    assert await repo.get_department_role_id(G1, sub) == 50
    assert await repo.get_department_role_id(G1, None) is None
    assert await repo.category_path(G1, sub) == "Patrol → Area"


async def test_delete_category_cascades(repo):
    root = await repo.create_category(G1, name="Patrol", parent_id=None, emoji=None,
                                      department_role_id=None, created_by=1)
    sub = await repo.create_category(G1, name="Area", parent_id=root, emoji=None,
                                     department_role_id=None, created_by=1)
    await repo.create_preset(G1, name="Officer", role_ids=[1], created_by=1, category_id=sub)
    await repo.create_preset(G1, name="Chief", role_ids=[2], created_by=1, category_id=root)
    keep = await repo.create_preset(G1, name="Loose", role_ids=[3], created_by=1)
    removed = await repo.delete_category(G1, root)
    assert removed == 2
    assert await repo.list_all_categories(G1) == []
    assert [p["preset_id"] for p in await repo.list_all_presets(G1)] == [keep]


async def test_preset_name_unique_per_category(repo):
    root = await repo.create_category(G1, name="Patrol", parent_id=None, emoji=None,
                                      department_role_id=None, created_by=1)
    await repo.create_preset(G1, name="Officer", role_ids=[1], created_by=1)
    with pytest.raises(ValueError):
        await repo.create_preset(G1, name="officer", role_ids=[2], created_by=1)  # без категории
    # В другой категории и в другой фракции — можно
    await repo.create_preset(G1, name="Officer", role_ids=[2], created_by=1, category_id=root)
    await repo.create_preset(G2, name="Officer", role_ids=[2], created_by=1)


async def test_preset_update_and_audit(repo):
    pid = await repo.create_preset(G1, name="Officer", role_ids=[1, 2], created_by=7,
                                   group_role_id=9, description="d")
    preset = await repo.get_preset(G1, pid)
    assert preset["role_ids"] == [1, 2] and preset["group_role_id"] == 9
    await repo.update_preset(G1, pid, 8, role_ids=[3], sort_order=1)
    preset = await repo.get_preset(G1, pid)
    assert preset["role_ids"] == [3] and preset["sort_order"] == 1
    await repo.delete_preset(G1, pid, 8)
    assert await repo.get_preset(G1, pid) is None
    history = await repo.get_preset_history(G1, "Officer")
    assert [h["action"] for h in history] == ["delete", "update", "create"]
    assert await repo.get_preset_history(G2) == []


async def test_presets_sorted_by_order_then_name(repo):
    await repo.create_preset(G1, name="Bravo", role_ids=[1], created_by=1)
    await repo.create_preset(G1, name="Alpha", role_ids=[1], created_by=1)
    await repo.create_preset(G1, name="Zulu", role_ids=[1], created_by=1, sort_order=1)
    names = [p["name"] for p in await repo.list_presets(G1, None)]
    assert names == ["Zulu", "Alpha", "Bravo"]


async def test_reject_reason_crud(repo):
    rid = await repo.create_reason(G1, reason_text="Нет формы", dm_template="Текст", created_by=1)
    await repo.update_reason(G1, rid, reason_text="Нет анкеты", dm_template=None)
    reason = await repo.get_reason(G1, rid)
    assert reason["reason_text"] == "Нет анкеты" and reason["dm_template"] is None
    assert await repo.get_reason(G2, rid) is None
    await repo.delete_reason(G1, rid)
    assert await repo.get_reason(G1, rid) is None


async def test_request_snapshot_roundtrip(repo):
    await make_request(repo)
    req = await repo.get_request(1)
    assert req["snapshot"] == {"display_name": "John", "role_ids": [1, 2]}
    assert "embed" not in req
    await repo.set_applied_nickname(1, "John Doe (jd)")
    await repo.set_outcome_note(1, "Не выдано: X")
    req = await repo.get_request(1)
    assert req["nickname_changed"] == 1 and req["applied_nickname"] == "John Doe (jd)"
    assert req["outcome_note"] == "Не выдано: X"


async def test_finish_request_stores_outcome_and_reopen_clears_it(repo):
    await make_request(repo)
    await repo.finish_request(1, status="approved", finished_by=9, outcome_note="note")
    assert (await repo.get_request(1))["outcome_note"] == "note"
    await repo.reopen_request(1)
    assert (await repo.get_request(1))["outcome_note"] is None


async def test_migration_adds_columns_to_first_version_table(tmp_path):
    """БД первой версии запросника (без snapshot/category_id/…) догоняет схему."""
    import aiosqlite
    path = str(tmp_path / "old.db")
    async with aiosqlite.connect(path) as db:
        await db.execute("""
            CREATE TABLE role_requests (
                message_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                ic_nickname TEXT, ooc_nickname TEXT, requested_roles TEXT, forum_account TEXT,
                embed TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'approved', 'rejected', 'deleted')),
                finished_by INTEGER, applied_preset_id INTEGER, reject_reason TEXT,
                nickname_changed INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, finished_at TIMESTAMP,
                last_reminder_at TIMESTAMP, reminder_count INTEGER NOT NULL DEFAULT 0)
        """)
        await db.execute(
            "INSERT INTO role_requests (message_id, guild_id, channel_id, user_id, embed) "
            "VALUES (5, 1, 2, 3, '{\"title\": \"old\"}')"
        )
        await db.commit()
    await initialize_database(path)
    ops = DatabaseOperations(path)
    await ops.connect()
    try:
        repo = FactionRequestsRepository(ops)
        old = await repo.get_request(5)
        assert old["snapshot"] == {} and old["category_id"] is None
        await repo.create_request(
            message_id=6, guild_id=1, channel_id=2, user_id=4, ic_nickname="a",
            ooc_nickname="b", requested_roles="c", forum_account="d",
            category_id=7, snapshot={"x": 1},
        )
        new = await repo.get_request(6)
        assert new["category_id"] == 7 and new["snapshot"] == {"x": 1}
    finally:
        await ops.close()

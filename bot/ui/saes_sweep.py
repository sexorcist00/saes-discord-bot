"""
/saes_sweep — массовая чистка ролей у тех, кого нет в Discord САЕС.

Предпросмотр (эфемерно, только для запустившего администратора): по каждому
фракционному серверу — сколько человек и ролей затронет, сколько админов
пропущено, где откроются приватные ветки, если ЛС закрыты; полный список —
файлом. Серверы можно исключить. Роли снимаются только после «Снять роли».
Ход и итог — обычным сообщением в канале (оно не протухает, в отличие от
эфемерного ответа, который живёт 15 минут).
"""

from __future__ import annotations

import io
from typing import List, Optional

import discord

from bot.ui import v2
from bot.utils.logger import get_logger

logger = get_logger("ui.saes_sweep")

PLAN_FILE = "saes-sweep-plan.csv"


def _is_admin(member) -> bool:
    perms = getattr(member, "guild_permissions", None)
    return bool(perms and perms.administrator)


def plan_text(plan, invite: Optional[str]) -> str:
    lines = []
    for gp in plan.guilds:
        line = f"**{v2.esc(gp.guild.name)}** — {len(gp.targets)} чел., {gp.roles_count} ролей"
        if gp.skipped_admins:
            line += f" · админов пропущено: {gp.skipped_admins}"
        if gp.targets:
            line += (f"\n-# ветки, если ЛС закрыты: {v2.esc(gp.channel_note)}" if gp.channel
                     else f"\n-# ⚠️ ветку открыть негде: {v2.esc(gp.channel_note)}")
        lines.append(line)
    users = len(plan.users)
    text = (f"## Чистка: роли у тех, кого нет в САЕС\n"
            f"Затронет **{users}** чел. на {sum(1 for g in plan.guilds if g.targets)} серверах.\n"
            "Каждому — ЛС с причиной"
            + (f" и приглашением {invite}" if invite else " (приглашение в конфиге не задано!)")
            + ". Если ЛС закрыты — приватная ветка на сервере. Роли вернутся сами, "
            "когда человек зайдёт в САЕС (без срока). Роли из `keep_role_ids` не снимаются.")
    return text + "\n\n" + v2.bullet_list(lines, "_Фракционных серверов нет._")


class SweepPreview(discord.ui.LayoutView):
    def __init__(self, cog, owner_id: int, plan, selected: Optional[List[int]] = None):
        super().__init__(timeout=900)
        self.cog = cog
        self.owner_id = owner_id
        self.plan = plan
        all_guilds = cog._get_fraction_guilds()
        self.selected = selected if selected is not None else [g.id for g in all_guilds]

        servers = discord.ui.Select(
            placeholder="Серверы для чистки", min_values=1, max_values=max(1, min(25, len(all_guilds))),
            options=[discord.SelectOption(label=g.name[:100], value=str(g.id), default=g.id in self.selected)
                     for g in all_guilds[:25]] or [discord.SelectOption(label="—", value="0")],
        )
        servers.callback = self._on_servers
        self.servers = servers

        users = len(plan.users)
        run = discord.ui.Button(label=f"Снять роли ({users} чел.)", style=discord.ButtonStyle.red,
                                disabled=users == 0)
        run.callback = self._on_run
        cancel = discord.ui.Button(label="Отмена", style=discord.ButtonStyle.gray)
        cancel.callback = self._on_cancel

        self.add_item(v2.container(
            plan_text(plan, cog.invite),
            discord.ui.File(f"attachment://{PLAN_FILE}"),
            v2.sep(),
            "**Серверы**",
            v2.row(servers),
            v2.row(run, cancel),
            color=v2.COLOR_ERROR,
        ))

    @staticmethod
    def plan_file(plan) -> discord.File:
        return discord.File(io.BytesIO(plan.csv().encode("utf-8-sig")), filename=PLAN_FILE)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id or not _is_admin(interaction.user):
            await interaction.response.send_message("Это окно открыто другим администратором.", ephemeral=True)
            return False
        return True

    async def _on_servers(self, interaction: discord.Interaction):
        await interaction.response.defer()
        selected = [int(v) for v in self.servers.values]
        try:
            plan = await self.cog.plan_sweep(selected)
        except Exception as e:  # noqa: BLE001 — сказать администратору, а не молчать
            logger.error(f"/saes_sweep: план не составлен: {e}", exc_info=True)
            await interaction.followup.send(view=v2.fail(_plan_error(e)), ephemeral=True)
            return
        view = SweepPreview(self.cog, self.owner_id, plan, selected)
        await interaction.edit_original_response(view=view, attachments=[self.plan_file(plan)])

    async def _on_cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=v2.notice("Чистка отменена."), attachments=[])

    async def _on_run(self, interaction: discord.Interaction):
        if self.cog.sweep_running:
            await interaction.response.send_message("Чистка уже идёт.", ephemeral=True)
            return
        self.cog.sweep_running = True
        try:
            await interaction.response.edit_message(
                view=v2.notice("Чистка запущена — ход и итог в сообщении в этом канале."), attachments=[]
            )
            try:
                fresh = await self.cog.plan_sweep(self.selected)  # свежие роли на момент запуска
            except Exception as e:  # noqa: BLE001 — сказать администратору, а не молчать
                logger.error(f"Чистка не запущена: план не составлен: {e}", exc_info=True)
                await interaction.followup.send(view=v2.fail(_plan_error(e)), ephemeral=True)
                return
            # Только те, кого администратор видел в окне: новые люди — в следующий запуск
            await run_with_progress(self.cog, interaction, fresh.only_users(self.plan.users))
        finally:
            self.cog.sweep_running = False


def progress_view(report, *, done: bool, started_by: int) -> discord.ui.LayoutView:
    head = "## ✅ Чистка завершена" if done else "## ⏳ Идёт чистка ролей"
    body = (f"Запустил <@{started_by}>\n"
            f"Обработано: **{report.users_done}** из {report.users_total} · ролей снято: {report.roles_removed}\n"
            f"Уведомлены в ЛС: **{report.dm_ok}** · в приватной ветке: **{report.thread_ok}** · "
            f"не дошло: **{len(report.unreached)}**\n"
            f"Успели зайти в САЕС (не тронуты): {report.joined_meanwhile}")
    if report.errors:
        body += f"\nОшибок: {len(report.errors)}"
    blocks = [head, body]
    if done and (report.unreached or report.errors):
        blocks.append(discord.ui.File("attachment://saes-sweep-unreached.txt"))
    return v2.panel(*blocks, color=v2.COLOR_OK if done else v2.COLOR_PENDING)


async def run_with_progress(cog, interaction: discord.Interaction, plan) -> None:
    starter = interaction.user.id
    try:
        message = await interaction.channel.send(
            view=progress_view(_empty_report(plan), done=False, started_by=starter),
            allowed_mentions=v2.NO_MENTIONS,
        )
    except discord.HTTPException as e:
        # Без сообщения о ходе чистку не запускаем: итог иначе потеряется
        logger.error(f"Чистка не запущена: нельзя написать в канал {interaction.channel}: {e}")
        await interaction.followup.send(
            view=v2.fail("Бот не может писать в этот канал — запустите чистку там, где может."),
            ephemeral=True,
        )
        return

    async def progress(report):
        try:
            await message.edit(view=progress_view(report, done=False, started_by=starter))
        except discord.HTTPException:
            pass

    report = await cog.run_sweep(plan, progress)
    logger.info(f"Чистка завершена ({starter}): {report}")
    final = progress_view(report, done=True, started_by=starter)
    try:
        await message.edit(view=final, attachments=_report_files(report))
    except discord.HTTPException as e:
        # Сообщение о ходе удалили или его нельзя править — итог шлём новым
        logger.warning(f"Не удалось обновить сообщение чистки: {e}")
        await interaction.channel.send(view=final, files=_report_files(report),
                                       allowed_mentions=v2.NO_MENTIONS)


def _report_files(report) -> List[discord.File]:
    if not (report.unreached or report.errors):
        return []
    text = "Не дошло уведомление:\n" + "\n".join(report.unreached or ["—"])
    if report.errors:
        text += "\n\nОшибки:\n" + "\n".join(report.errors)
    return [discord.File(io.BytesIO(text.encode("utf-8-sig")), filename="saes-sweep-unreached.txt")]


def _plan_error(e: Exception) -> str:
    from bot.cogs.membership import SweepError
    if isinstance(e, SweepError):
        return str(e)
    return f"Не удалось составить список: {e.__class__.__name__} {e}. Ничего не снято, попробуйте ещё раз."


def _empty_report(plan):
    from bot.cogs.membership import SweepReport
    return SweepReport(users_total=len(plan.users))


async def open_sweep_preview(cog, interaction: discord.Interaction) -> None:
    main_id = cog.bot.config.get_main_server_id()
    if interaction.guild is None or interaction.guild.id != main_id or not _is_admin(interaction.user):
        await interaction.response.send_message(
            "❌ Команда для администраторов главного сервера САЕС.", ephemeral=True
        )
        return
    if cog.sweep_running:
        await interaction.response.send_message("Чистка уже идёт.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        plan = await cog.plan_sweep()
    except Exception as e:  # noqa: BLE001 — иначе окно «думает» вечно
        logger.error(f"/saes_sweep: план не составлен: {e}", exc_info=True)
        await interaction.followup.send(view=v2.fail(_plan_error(e)), ephemeral=True)
        return
    await interaction.followup.send(
        view=SweepPreview(cog, interaction.user.id, plan), file=SweepPreview.plan_file(plan), ephemeral=True
    )

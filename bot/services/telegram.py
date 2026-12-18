"""
Telegram-часть каллаутов: один бот во всех беседах фракций.

Живёт в том же процессе, что и Discord-бот: голый Bot API через aiohttp и
long polling (getUpdates), без отдельного фреймворка.

В беседе:
  /link КОД  — привязать беседу к фракции (код выдаёт /callout link в Discord фракции);
  /unlink    — отвязать (только администраторы беседы);
  /status    — к какой фракции привязана беседа.
Бота удалили из беседы — привязка снимается сама. Группа стала супергруппой —
chat_id обновляется.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

import aiohttp

from bot.core import callouts as core
from bot.database.callouts import CODE_KIND_TG, CalloutsRepository
from bot.utils.logger import get_logger

logger = get_logger("services.telegram")

API_BASE = "https://api.telegram.org"
POLL_TIMEOUT = 50          # секунд long polling
GROUP_TYPES = {"group", "supergroup"}
ADMIN_STATUSES = {"creator", "administrator"}
GONE_STATUSES = {"left", "kicked"}


class TelegramError(Exception):
    def __init__(self, error_code: int, description: str, parameters: Optional[dict] = None):
        super().__init__(f"{error_code}: {description}")
        self.error_code = error_code
        self.description = description or ""
        self.parameters = parameters or {}


class TelegramClient:
    """Минимальный клиент Bot API: один метод call()."""

    def __init__(self, token: str, session: Optional[aiohttp.ClientSession] = None):
        self._token = token
        self._session = session

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def call(self, method: str, *, http_timeout: float = 15, **params: Any) -> Any:
        session = await self._get_session()
        url = f"{API_BASE}/bot{self._token}/{method}"
        payload = {k: v for k, v in params.items() if v is not None}
        timeout = aiohttp.ClientTimeout(total=http_timeout)
        async with session.post(url, json=payload, timeout=timeout) as resp:
            data = await resp.json(content_type=None)
        if not data.get("ok"):
            raise TelegramError(
                int(data.get("error_code") or resp.status),
                str(data.get("description") or ""),
                data.get("parameters"),
            )
        return data.get("result")

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()


class CalloutTelegram:
    """Привязка бесед и рассылка запросов."""

    def __init__(self, client: TelegramClient, repo: CalloutsRepository):
        self.client = client
        self.repo = repo
        self.username: Optional[str] = None
        self._offset = 0
        self._task: Optional[asyncio.Task] = None

    # ─────────────────────────── Жизненный цикл ───────────────────────────

    async def start(self) -> None:
        me = await self.client.call("getMe")
        self.username = me.get("username")
        # getUpdates не работает, пока у бота стоит webhook
        await self.client.call("deleteWebhook")
        self._task = asyncio.create_task(self._poll_loop())
        logger.info(f"Telegram-бот каллаутов запущен: @{self.username}")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self.client.close()

    async def _poll_loop(self) -> None:
        while True:
            try:
                updates = await self.client.call(
                    "getUpdates", http_timeout=POLL_TIMEOUT + 15,
                    offset=self._offset, timeout=POLL_TIMEOUT,
                    allowed_updates=["message", "my_chat_member"],
                )
                for update in updates or []:
                    self._offset = max(self._offset, int(update.get("update_id", 0)) + 1)
                    try:
                        await self.handle_update(update)
                    except Exception as e:  # noqa: BLE001 — одно обновление не должно ронять опрос
                        logger.error(f"Ошибка обработки обновления Telegram: {e}", exc_info=True)
            except asyncio.CancelledError:
                raise
            except TelegramError as e:
                pause = 30 if e.error_code == 409 else 5
                logger.warning(f"getUpdates: {e}; пауза {pause} с")
                await asyncio.sleep(pause)
            except Exception as e:  # noqa: BLE001 — сеть, таймауты
                logger.warning(f"getUpdates: {type(e).__name__}: {e}; пауза 5 с")
                await asyncio.sleep(5)

    # ─────────────────────────── Входящие ───────────────────────────

    async def handle_update(self, update: Dict[str, Any]) -> None:
        member_update = update.get("my_chat_member")
        if member_update:
            await self._on_my_chat_member(member_update)
            return
        message = update.get("message")
        if message:
            await self._on_message(message)

    async def _on_my_chat_member(self, upd: Dict[str, Any]) -> None:
        chat = upd.get("chat") or {}
        status = (upd.get("new_chat_member") or {}).get("status")
        if status in GONE_STATUSES and chat.get("id") is not None:
            if await self.repo.unlink_chat(int(chat["id"])):
                logger.info(f"Бота убрали из беседы {chat.get('id')} ({chat.get('title')}) — привязка снята")

    async def _on_message(self, message: Dict[str, Any]) -> None:
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if chat_id is None:
            return
        chat_id = int(chat_id)

        if message.get("migrate_to_chat_id"):
            await self.repo.migrate_chat(chat_id, int(message["migrate_to_chat_id"]))
            logger.info(f"Беседа {chat_id} стала супергруппой {message['migrate_to_chat_id']}")
            return
        if message.get("new_chat_title"):
            await self.repo.update_chat_title(chat_id, message["new_chat_title"])
            return

        command = core.parse_tg_command(message.get("text"), self.username)
        if command is None:
            return

        if chat.get("type") not in GROUP_TYPES:
            if command.name in {"start", "help", "link"}:
                await self._reply(chat_id, message, self._howto_text())
            return

        if command.name == "link":
            await self._cmd_link(chat, message, command.args)
        elif command.name == "unlink":
            await self._cmd_unlink(chat, message)
        elif command.name in {"status", "start", "help"}:
            await self._cmd_status(chat, message)

    def _howto_text(self) -> str:
        bot = f"@{self.username}" if self.username else "бота"
        return (
            "Я пересылаю запросы из Discord фракций в беседы Telegram.\n\n"
            f"1. Добавьте {bot} в беседу.\n"
            "2. В Discord вашей фракции выполните /callout link и получите код.\n"
            f"3. В беседе напишите: /link{self._mention()} КОД"
        )

    def _mention(self) -> str:
        return f"@{self.username}" if self.username else ""

    async def _cmd_link(self, chat: dict, message: dict, args: str) -> None:
        chat_id = int(chat["id"])
        code = core.normalize_code(args)
        if code is None:
            await self._reply(chat_id, message, f"Напишите код из Discord: /link{self._mention()} ABCD-EFGH")
            return
        found = await self.repo.consume_code(code, CODE_KIND_TG)
        if found is None:
            await self._reply(chat_id, message, "Код не подошёл: он неверный, уже использован или просрочен. "
                                                "Получите новый в Discord фракции: /callout link")
            return
        user_id = (message.get("from") or {}).get("id")
        await self.repo.link_chat(chat_id, found.faction_role_id, chat.get("title"), user_id)
        logger.info(f"Беседа {chat_id} ({chat.get('title')}) привязана к фракции {found.faction_name}")
        await self._reply(chat_id, message, f"Готово: беседа привязана к фракции {found.faction_name}. "
                                            "Сюда будут приходить запросы из Discord.")

    async def _cmd_unlink(self, chat: dict, message: dict) -> None:
        chat_id = int(chat["id"])
        user_id = (message.get("from") or {}).get("id")
        if not await self._is_chat_admin(chat_id, user_id):
            await self._reply(chat_id, message, "Отвязать беседу могут только её администраторы.")
            return
        if await self.repo.unlink_chat(chat_id):
            await self._reply(chat_id, message, "Беседа отвязана, запросы сюда больше не придут.")
        else:
            await self._reply(chat_id, message, "Беседа и так не привязана.")

    async def _cmd_status(self, chat: dict, message: dict) -> None:
        chat_id = int(chat["id"])
        linked = await self.repo.get_chat(chat_id)
        if linked is None:
            await self._reply(chat_id, message, "Беседа не привязана.\n\n" + self._howto_text())
            return
        name = await self._faction_name(linked["faction_role_id"])
        await self._reply(chat_id, message, f"Беседа привязана к фракции {name}.")

    async def _faction_name(self, faction_role_id: int) -> str:
        for target in await self.repo.list_targets():
            if target["faction_role_id"] == faction_role_id:
                return target["faction_name"]
        return str(faction_role_id)

    async def _is_chat_admin(self, chat_id: int, user_id: Optional[int]) -> bool:
        if user_id is None:
            return False
        try:
            member = await self.client.call("getChatMember", chat_id=chat_id, user_id=user_id)
        except TelegramError:
            return False
        return (member or {}).get("status") in ADMIN_STATUSES

    async def _reply(self, chat_id: int, message: dict, text: str) -> None:
        try:
            await self.client.call(
                "sendMessage", chat_id=chat_id, text=text,
                reply_parameters={"message_id": message.get("message_id"),
                                  "allow_sending_without_reply": True},
            )
        except TelegramError as e:
            logger.warning(f"Не удалось ответить в беседу {chat_id}: {e}")

    # ─────────────────────────── Рассылка ───────────────────────────

    async def send_callout(self, faction_role_id: int, text: str) -> int:
        """Разослать запрос во все беседы фракции. Возвращает число доставок."""
        delivered = 0
        for chat in await self.repo.list_chats(faction_role_id):
            if await self._send_html(int(chat["chat_id"]), text):
                delivered += 1
        return delivered

    async def _send_html(self, chat_id: int, text: str, *, retry: bool = True) -> bool:
        try:
            await self.client.call(
                "sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                link_preview_options={"is_disabled": True},
            )
            return True
        except TelegramError as e:
            new_id = e.parameters.get("migrate_to_chat_id")
            if new_id and retry:
                await self.repo.migrate_chat(chat_id, int(new_id))
                return await self._send_html(int(new_id), text, retry=False)
            retry_after = e.parameters.get("retry_after")
            if e.error_code == 429 and retry_after and retry:
                await asyncio.sleep(min(float(retry_after), 30))
                return await self._send_html(chat_id, text, retry=False)
            if e.error_code == 403 or "chat not found" in e.description.lower():
                await self.repo.unlink_chat(chat_id)
                logger.info(f"Беседа {chat_id} недоступна ({e}) — привязка снята")
                return False
            logger.warning(f"Не удалось отправить запрос в беседу {chat_id}: {e}")
            return False
        except Exception as e:  # noqa: BLE001 — сеть
            logger.warning(f"Не удалось отправить запрос в беседу {chat_id}: {type(e).__name__}: {e}")
            return False

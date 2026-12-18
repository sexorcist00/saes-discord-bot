"""
Главный модуль бота - инициализация и настройка
"""

import discord
from discord.ext import commands
import asyncio
from pathlib import Path

from bot.config import Config
from bot.database.models import initialize_database
from bot.database.operations import DatabaseOperations
from bot.utils.logger import get_logger
from bot.utils.errors import ConfigurationError

logger = get_logger("main")


class RoleSyncBot(commands.Bot):
    """Основной класс Discord бота для синхронизации ролей"""

    def __init__(self):
        """Инициализация бота"""

        # Настраиваем intents (необходимые разрешения для бота)
        intents = discord.Intents.default()
        intents.guilds = True  # Доступ к серверам
        intents.members = True  # Доступ к информации о участниках
        intents.message_content = True  # Доступ к содержимому сообщений

        # Загружаем конфигурацию
        try:
            self.config = Config()
            logger.info("Конфигурация успешно загружена")
        except ConfigurationError as e:
            logger.critical(f"Ошибка загрузки конфигурации: {e}")
            raise

        # Инициализируем бота с префиксом команд
        super().__init__(
            command_prefix=self.config.get_command_prefix(),
            intents=intents,
            help_command=None  # Отключаем стандартную команду help
        )

        # Инициализируем database operations
        self.db = None

        # Общий RoleMapper для всех cogs (создаётся в setup_hook)
        self.role_mapper = None

        # HTTP API авторизации ObjMapper (aiohttp runner, создаётся в setup_hook)
        self.objmapper_api_runner = None
        self.roles_api_runner = None

        # Координатор пожара ObjMapper + его фоновая tick-задача (создаются в setup_hook)
        self.fire = None
        self._fire_task = None
        # Реестр WebSocket-воркеров пожара: user_id -> WebSocketResponse (заполняется в api/server)
        self.fire_ws = {}

        # Audit-логгер важных событий (канал настраивается через /setup)
        self.audit = None

        # Хранилище запросника ролей фракций (создаётся в setup_hook)
        self.faction_requests = None

        # Провайдер форума и валидатор заявок (источник истины), создаются в setup_hook
        self.forum_provider = None
        self.request_validator = None

        # Каллауты: хранилище и Telegram-бот (создаются в cog callouts)
        self.callouts = None
        self.callout_tg = None

        # Блокировки синхронизации команд по серверам: несколько cogs добавляют
        # свои группы на один сервер, и их sync не должны обгонять друг друга
        self._guild_sync_locks: dict[int, asyncio.Lock] = {}

        # Флаг готовности
        self.is_ready = False

    async def setup_hook(self):
        """
        Этот метод вызывается при инициализации бота перед подключением к Discord.
        Здесь мы инициализируем БД и загружаем cogs.
        """
        logger.info("Инициализация бота...")

        # Инициализируем базу данных
        try:
            db_path = self.config.get_database_path()
            await initialize_database(db_path)
            self.db = DatabaseOperations(db_path)
            logger.info("База данных инициализирована")

            # Кешируем маппинги ролей в БД
            await self._cache_role_mappings()

            # Создаём единый RoleMapper, общий для всех cogs.
            # Так add/remove/reload маппингов из одной команды видят все компоненты.
            from bot.core.role_mapper import RoleMapper
            self.role_mapper = RoleMapper(self.config, self.db)
            await self.role_mapper.initialize()
            logger.info("Общий RoleMapper инициализирован")

            # Хранилище запросника ролей фракций (поверх того же подключения)
            from bot.database.faction_requests import FactionRequestsRepository
            self.faction_requests = FactionRequestsRepository(self.db)

            # Провайдер форума + валидатор заявок (источник истины).
            # Независимы от ObjMapper API.
            from bot.core.forum_provider import create_forum_provider
            from bot.core.request_validator import RequestValidator
            self.forum_provider = create_forum_provider(self.config)
            self.request_validator = RequestValidator(self.forum_provider)
            logger.info(
                f"Провайдер форума: {type(self.forum_provider).__name__} "
                f"(forum_enabled={self.config.is_forum_enabled()})"
            )

        except Exception as e:
            logger.error(f"Ошибка инициализации базы данных: {e}", exc_info=True)
            raise

        # Audit-логгер (канал берётся из bot_settings, настраивается через /setup)
        from bot.core.audit import AuditLogger
        self.audit = AuditLogger(self)

        # Загрузка cogs
        await self.load_extension("bot.cogs.sync_button")
        await self.load_extension("bot.cogs.role_monitor")
        await self.load_extension("bot.cogs.admin_commands")
        await self.load_extension("bot.cogs.role_links")
        await self.load_extension("bot.cogs.stats_commands")
        await self.load_extension("bot.cogs.setup_commands")
        await self.load_extension("bot.cogs.membership")
        logger.info("Все cogs загружены успешно")

        # Запросник ролей фракций (опционально): /faction на фракционных серверах
        if self.config.is_requests_enabled():
            await self.load_extension("bot.cogs.faction_requests")
            logger.info("Запросник ролей фракций включён")
        else:
            logger.info("Запросник ролей фракций отключён в конфиге")

        # Каллауты (опционально): запросы в другие фракции → Telegram-беседы
        if self.config.is_callouts_enabled():
            await self.load_extension("bot.cogs.callouts")
            logger.info("Каллауты включены")
        else:
            logger.info("Каллауты отключены в конфиге")

        # ObjMapper: команда выдачи токена + HTTP API авторизации (опционально)
        if self.config.is_objmapper_enabled():
            try:
                await self.load_extension("bot.cogs.objmapper_commands")
                await self.load_extension("bot.cogs.objmapper_stats")
                # Координатор пожара создаём ДО start_api (build_app читает bot.fire).
                if self.config.is_fire_enabled():
                    from bot.services.fire_coordinator import FireCoordinator, FireConfig
                    self.fire = FireCoordinator(FireConfig(**self.config.get_fire_params()))
                    self._fire_task = asyncio.create_task(self._fire_tick_loop())
                    logger.info("Fire: координатор пожара запущен")
                from bot.api.server import start_api
                self.objmapper_api_runner = await start_api(self)
                logger.info("ObjMapper: cog и HTTP API инициализированы")
            except Exception as e:
                logger.error(f"Ошибка инициализации ObjMapper API: {e}", exc_info=True)
        else:
            logger.info("ObjMapper API отключён в конфиге")

        try:
            from bot.api.roles import start_roles_api
            self.roles_api_runner = await start_roles_api(self)
        except Exception:
            logger.exception("Ошибка запуска API ролей сайта")

        logger.info("Setup hook завершен")

    async def sync_guild_tree(self, guild: discord.abc.Snowflake) -> None:
        """Синхронизировать команды сервера. Payload собирается под блокировкой,
        поэтому последний sync всегда несёт все добавленные к этому моменту группы."""
        lock = self._guild_sync_locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            await self.tree.sync(guild=guild)

    async def _fire_tick_loop(self):
        """Фоновый tick пожара (раз в секунду): heat/реквью/GC + раздача заданий
        воркерам по сокетам и рассылка состояния очагов."""
        import asyncio as _asyncio
        from bot.api.server import fire_push_dispatch, fire_push_states
        while True:
            await _asyncio.sleep(1.0)
            try:
                self.fire.tick()
                await fire_push_dispatch(self)
                await fire_push_states(self)
            except Exception as e:  # noqa: BLE001 — тик не должен ронять бота
                logger.error(f"Fire tick error: {e}", exc_info=True)

    async def _cache_role_mappings(self):
        """Кешировать маппинги ролей в базе данных"""
        try:
            # Очищаем старый кеш
            await self.db.clear_mapping_cache()

            # Загружаем маппинги из конфигурации
            mappings = self.config.get_role_mappings()

            # Кешируем каждый маппинг
            for mapping in mappings:
                await self.db.cache_role_mapping(
                    mapping_id=mapping.id,
                    source_server_id=mapping.source_server_id,
                    source_role_id=mapping.source_role_id,
                    target_server_id=mapping.target_server_id,
                    target_role_id=mapping.target_role_id,
                    enabled=mapping.enabled,
                    description=mapping.description
                )

            logger.info(f"Закешировано {len(mappings)} маппингов ролей")

        except Exception as e:
            logger.error(f"Ошибка кеширования маппингов: {e}", exc_info=True)

    async def on_ready(self):
        """Событие: бот подключился к Discord и готов к работе"""
        if self.is_ready:
            return

        self.is_ready = True

        logger.info("=" * 50)
        logger.info(f"Бот подключен как: {self.user.name} (ID: {self.user.id})")
        logger.info(f"Discord.py версия: {discord.__version__}")
        logger.info(f"Серверов: {len(self.guilds)}")
        logger.info("=" * 50)

        # Выводим список серверов
        for guild in self.guilds:
            logger.info(f"  - {guild.name} (ID: {guild.id}, участников: {guild.member_count})")

        # Проверяем наличие главного сервера
        main_server_id = self.config.get_main_server_id()
        main_guild = self.get_guild(main_server_id)

        if main_guild:
            logger.info(f"Главный сервер найден: {main_guild.name}")
        else:
            logger.warning(f"ВНИМАНИЕ: Главный сервер (ID: {main_server_id}) не найден!")
            logger.warning("Проверьте настройки main_server_id в config.yaml")

        # Синхронизация slash команд только для главного сервера
        try:
            guild = discord.Object(id=main_server_id)

            # Копируем все команды в главный сервер
            self.tree.copy_global_to(guild=guild)

            # Синхронизируем команды только с главным сервером (мгновенно)
            synced = await self.tree.sync(guild=guild)
            logger.info(f"✅ Синхронизировано {len(synced)} команд для главного сервера")

            # Очищаем глобальные команды (выполняется один раз для удаления старых)
            # После первого запуска это будет просто синхронизация пустого списка
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
            logger.info("🌍 Глобальные команды очищены")

        except Exception as e:
            logger.error(f"❌ Ошибка синхронизации команд: {e}")

        # Подсказка по первоначальной настройке, если audit-канал ещё не выбран
        try:
            if self.audit and not await self.audit.is_configured():
                logger.warning("⚙️  Бот не настроен: канал audit-логов не выбран. "
                               "Выполните /setup на главном сервере.")
        except Exception:  # noqa: BLE001
            pass

        logger.info("Бот полностью готов к работе!")

    async def on_guild_join(self, guild: discord.Guild):
        """Событие: бот присоединился к новому серверу"""
        logger.info(f"Присоединились к новому серверу: {guild.name} (ID: {guild.id})")

    async def on_guild_remove(self, guild: discord.Guild):
        """Событие: бот покинул сервер"""
        logger.info(f"Покинули сервер: {guild.name} (ID: {guild.id})")

    async def on_command_error(self, ctx: commands.Context, error: Exception):
        """Обработка ошибок команд"""
        if isinstance(error, commands.CommandNotFound):
            return  # Игнорируем несуществующие команды

        if isinstance(error, commands.MissingPermissions):
            await ctx.send("У вас нет прав для использования этой команды.")
            return

        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.send(f"Отсутствует обязательный аргумент: {error.param.name}")
            return

        # Логируем неожиданные ошибки
        logger.error(f"Ошибка при выполнении команды {ctx.command}: {error}", exc_info=True)
        await ctx.send("Произошла ошибка при выполнении команды. Проверьте логи.")

    async def close(self):
        """Корректное закрытие бота"""
        logger.info("Закрытие бота...")

        # Останавливаем фоновую tick-задачу пожара
        if self._fire_task:
            self._fire_task.cancel()
            try:
                await self._fire_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

        if self.roles_api_runner:
            try:
                await self.roles_api_runner.cleanup()
            except Exception:
                logger.exception("Ошибка остановки API ролей сайта")

        # Останавливаем HTTP API ObjMapper
        if self.objmapper_api_runner:
            try:
                await self.objmapper_api_runner.cleanup()
                logger.info("ObjMapper API остановлен")
            except Exception as e:
                logger.error(f"Ошибка остановки ObjMapper API: {e}", exc_info=True)

        # Останавливаем Telegram-бота каллаутов (до закрытия БД)
        if self.callout_tg:
            try:
                await self.callout_tg.close()
            except Exception as e:  # noqa: BLE001
                logger.error(f"Ошибка остановки Telegram-бота: {e}", exc_info=True)
            self.callout_tg = None

        # Закрываем провайдер форума (HTTP-сессию)
        if self.forum_provider:
            try:
                await self.forum_provider.close()
                logger.info("Провайдер форума закрыт")
            except Exception as e:
                logger.error(f"Ошибка закрытия провайдера форума: {e}", exc_info=True)

        # Закрываем соединение с БД
        if self.db:
            try:
                await self.db.close()
                logger.info("База данных закрыта")
            except Exception as e:
                logger.error(f"Ошибка закрытия БД: {e}", exc_info=True)

        # Закрываем Discord соединение
        await super().close()
        logger.info("Бот остановлен")

"""Запуск: читатель слушает все чаты в реальном времени, бот отвечает на кнопки.

На сервере работает бесконечно (RUN_SECONDS=0). В GitHub Actions живёт RUN_SECONDS секунд,
а при старте догоняет пропущенное с конца прошлого запуска."""

from __future__ import annotations

import asyncio
import logging
import time

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand
from telethon import TelegramClient, events, utils
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession

from .bot import build_router
from .config import Config
from .notifier import Notifier
from .pipeline import process
from .reader import build_post, chat_kind, download_photos
from .storage import Store

log = logging.getLogger("lotmon")

COVERED_KEY = "covered_until"   # до какого момента все сообщения точно просмотрены
SWEEP_SECONDS = 300             # страховка: раз в 5 минут перечитываем чаты с новыми сообщениями
MAINTENANCE_SECONDS = 6 * 3600  # чистка старого; сжатие файла — не чаще раза в сутки


class Monitor:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.reader = TelegramClient(StringSession(cfg.session), cfg.api_id, cfg.api_hash,
                                     flood_sleep_threshold=120)
        self.bot = Bot(cfg.bot_token)
        self.notifier: Notifier | None = None
        self.skip_chat_ids: set[int] = set()
        self.lock = asyncio.Lock()
        self.stats = {"checked": 0, "matched": 0, "sent": 0}
        self._rules: list = []
        self._rules_version = -1

    def rules(self) -> list:
        if self._rules_version != self.store.rules_version:
            self._rules = [s.rule() for s in self.store.searches(only_enabled=True)]
            self._rules_version = self.store.rules_version
        return self._rules

    # --- фильтр чатов ----------------------------------------------------
    def chat_allowed(self, chat) -> bool:
        if chat is None or getattr(chat, "id", None) in self.skip_chat_ids:
            return False
        try:
            peer_id = utils.get_peer_id(chat)
        except Exception:
            peer_id = None
        if self.store.is_chat_hidden(peer_id):
            return False  # скрыт кнопкой «Скрыть канал»
        kind = chat_kind(chat)
        if kind == "bot":
            return False
        if kind == "private":
            return bool(self.store.setting("include_private"))
        return True

    # --- обработка одного сообщения ----------------------------------------
    async def handle(self, msg, chat, is_edit: bool = False, max_age: float | None = None,
                     only: set[int] | None = None) -> None:
        if msg.out or not msg.message or not self.chat_allowed(chat):
            return
        self.stats["checked"] += 1
        # сначала дешёвая проверка текста, чтобы не дёргать Telegram зря
        if not any(rule.matches(msg.message) for rule in self.rules()
                   if only is None or rule.id in only):
            return
        age = time.time() - msg.date.timestamp()
        if is_edit and age > 3600 and not self.store.already_seen(msg.chat_id, msg.id, None):
            return  # правка (или реакция) на старом сообщении, которое мы не присылали
        self.stats["matched"] += 1
        post = await build_post(self.reader, msg, chat, is_edit=is_edit)
        async with self.lock:  # одно сообщение за раз: дедупликация без гонок
            decision = process(self.store, post, max_age_seconds=max_age, only_search_ids=only)
            if not decision:
                return
            photos = await download_photos(self.reader, msg)
            await self.notifier.send(decision, post, photos)
            self.stats["sent"] += 1
            if self.cfg.verbose:
                log.info("sent: %s | %s", post.chat_title, post.text[:80])

    async def on_new(self, event) -> None:
        if self.store.is_chat_hidden(event.chat_id):
            return  # скрытый канал: даже не запрашиваем его данные
        try:
            await self.handle(event.message, await event.get_chat(),
                              max_age=self.cfg.max_catchup_hours * 3600)
        except Exception:
            log.exception("new message failed")

    async def on_edit(self, event) -> None:
        if self.store.is_chat_hidden(event.chat_id):
            return
        try:
            await self.handle(event.message, await event.get_chat(), is_edit=True)
        except Exception:
            log.exception("edited message failed")

    # --- догоняем пропущенное ---------------------------------------------
    async def catch_up(self, since: float, only: set[int] | None = None, label: str = "catch-up") -> None:
        """Проходим диалоги с новыми сообщениями после since и смотрим их историю.
        only — проверять только эти поиски (для первичной проверки нового поиска)."""
        dialogs = read = 0
        async for dialog in self.reader.iter_dialogs():
            if dialog.date is None or dialog.date.timestamp() < since:
                continue  # закреплённые идут первыми, поэтому не прерываемся
            if not self.chat_allowed(dialog.entity):
                continue  # в том числе скрытые каналы: их историю не запрашиваем
            dialogs += 1
            batch = []
            try:
                async for msg in self.reader.iter_messages(dialog.entity, limit=1000):
                    if msg.date.timestamp() < since:
                        break
                    batch.append(msg)
            except FloodWaitError as e:
                await asyncio.sleep(e.seconds + 1)
            except Exception:
                log.exception("history read failed")
                continue
            read += len(batch)
            for msg in reversed(batch):
                try:
                    await self.handle(msg, dialog.entity, max_age=time.time() - since + 60, only=only)
                except Exception:
                    log.exception("catch-up message failed")
            await asyncio.sleep(0.4)  # бережём лимиты Telegram
        log.info("%s: %d chats with new messages, %d messages read", label, dialogs, read)

    async def sweep_loop(self) -> None:
        """Telegram присылает обновления не из всех каналов (особенно больших и неактивных),
        поэтому кроме живого потока периодически проходим чаты с новыми сообщениями."""
        last = time.time()
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            start = time.time()
            try:
                await self.catch_up(last - 60, label="sweep")
                last = start
            except Exception:
                log.exception("sweep failed")

    async def backfill(self) -> None:
        """Новый поиск один раз проверяет прошлые объявления за срок из своих настроек
        (backfill_hours). Поиски с одинаковым сроком проверяются одним проходом."""
        pending = self.store.pending_backfill()
        groups: dict[int, list[int]] = {}
        for sid in pending:
            groups.setdefault(self.store.search_setting(sid, "backfill_hours"), []).append(sid)
        for hours, ids in sorted(groups.items()):
            if hours > 0:
                await self.catch_up(time.time() - hours * 3600, only=set(ids),
                                    label=f"backfill {hours}h")
            self.store.mark_backfilled(ids)

    async def backfill_loop(self) -> None:
        while True:
            try:
                await self.backfill()
            except Exception:
                log.exception("backfill failed")
            await asyncio.sleep(15)

    def maintenance(self) -> None:
        removed = self.store.cleanup()
        vacuumed = self.store.vacuum_if_due()
        log.info("db: %s; removed fingerprints %d, history %d%s",
                 ", ".join(f"{k}={v}" for k, v in self.store.stats().items()),
                 removed["fingerprints"], removed["history"], "; vacuumed" if vacuumed else "")

    async def maintenance_loop(self) -> None:
        while True:
            try:
                self.maintenance()
            except Exception:
                log.exception("maintenance failed")
            await asyncio.sleep(MAINTENANCE_SECONDS)

    async def keep_covered(self, started: float, catchup_done: asyncio.Event) -> None:
        await catchup_done.wait()
        while True:
            self.store.set(COVERED_KEY, time.time() - 30)
            await asyncio.sleep(60)

    # --- жизненный цикл ----------------------------------------------------
    async def run(self) -> None:
        cfg, store = self.cfg, self.store
        await self.reader.connect()
        if not await self.reader.is_user_authorized():
            raise SystemExit("TG_SESSION недействительна: войди заново через python -m lotmon login")
        me = await self.reader.get_me()
        owner_id = cfg.owner_id or me.id
        bot_me = await self.bot.get_me()
        self.skip_chat_ids = {me.id, bot_me.id}
        self.notifier = Notifier(self.bot, owner_id)

        dp = Dispatcher()
        dp.include_router(build_router(store, owner_id))
        await self.bot.set_my_commands([
            BotCommand(command="menu", description="Меню"),
            BotCommand(command="check", description="Проверить текст на поиски"),
            BotCommand(command="help", description="Как писать шаблоны"),
        ])

        started = time.time()
        self.reader.add_event_handler(self.on_new, events.NewMessage())
        self.reader.add_event_handler(self.on_edit, events.MessageEdited())
        polling = asyncio.create_task(dp.start_polling(self.bot, handle_signals=False))

        covered = store.get(COVERED_KEY)
        oldest = started - cfg.max_catchup_hours * 3600
        catchup_done = asyncio.Event()
        keeper = asyncio.create_task(self.keep_covered(started, catchup_done))
        if covered:
            await self.catch_up(max(covered, oldest))
        else:
            log.info("first run: catch-up skipped, only new messages from now on")
        catchup_done.set()
        backfill = asyncio.create_task(self.backfill_loop())
        sweep = asyncio.create_task(self.sweep_loop())
        maintenance = asyncio.create_task(self.maintenance_loop())

        try:
            if cfg.run_seconds > 0:
                await asyncio.sleep(max(0, cfg.run_seconds - (time.time() - started)))
            else:
                await self.reader.run_until_disconnected()
        finally:
            keeper.cancel()
            backfill.cancel()
            sweep.cancel()
            maintenance.cancel()
            store.set(COVERED_KEY, time.time() - 30)
            try:
                await dp.stop_polling()
            except RuntimeError:
                polling.cancel()
            await asyncio.gather(polling, return_exceptions=True)
            await self.reader.disconnect()
            await self.bot.session.close()
            log.info("done: checked %(checked)d messages, matched %(matched)d, sent %(sent)d",
                     self.stats)


async def run(cfg: Config) -> None:
    store = Store(cfg.db_path)
    try:
        await Monitor(cfg, store).run()
    finally:
        store.close()

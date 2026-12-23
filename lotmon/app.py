"""Запуск: читатель слушает все чаты в реальном времени, бот отвечает на кнопки.

На сервере работает бесконечно (RUN_SECONDS=0). В GitHub Actions живёт RUN_SECONDS секунд,
а при старте догоняет пропущенное с конца прошлого запуска."""

from __future__ import annotations

import asyncio
import logging
import time

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import BotCommand
from telethon import TelegramClient, events, utils
from telethon.errors import AuthKeyError, AuthKeyNotFound, FloodWaitError, UnauthorizedError
from telethon.sessions import StringSession
from telethon.tl.functions.updates import GetStateRequest

from .bot import build_router
from .config import Config
from .notifier import Notifier
from .pipeline import about_followed, process
from .reader import build_post, chat_kind, download_photos
from .storage import Store

log = logging.getLogger("lotmon")

COVERED_KEY = "covered_until"   # до какого момента все сообщения точно просмотрены
SWEEP_SECONDS = 300             # страховка: раз в 5 минут перечитываем чаты с новыми сообщениями
SWEEP_RETRIES = 3               # сколько раз перечитать тот же отрезок, если часть не обработалась
MAINTENANCE_SECONDS = 6 * 3600  # чистка старого; сжатие файла — не чаще раза в сутки
OUTBOX_SECONDS = 5              # как часто смотрим, что пора дослать или поправить
RETRY_DELAYS = (15, 30, 60, 120, 300, 600, 1800)  # паузы между попытками, дальше раз в полчаса
EDIT_GAP = 1.5                  # пауза между правками разных карточек
PHOTO_TRIES = 2                 # после стольких неудач шлём объявление без фото
PHOTO_TIMEOUT = 120
FOLLOW_CHECK_SECONDS = 4 * 3600  # «Слежу»: как часто открываем известные посты лотов

OWNER_KEY = "owner_id"          # кому писать, если читатель уже не может войти
LOST_KEY = "login_lost_told"    # о потере входа уже сказали
LOGIN_ERRORS = (UnauthorizedError, AuthKeyError, AuthKeyNotFound)
LOGIN_LOST = """⚠️ <b>Вход в Telegram слетел.</b> Бот больше не видит чаты, новые объявления не приходят. Меню работает.

Что сделать на сервере, в папке tg-lot-monitor:
1. <code>sudo docker compose run --rm lotmon python -m lotmon login</code>
2. Новое значение <code>TG_SESSION</code> вписать в <code>.env</code>
3. <code>sudo docker compose up -d</code>"""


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
        self.login_lost = asyncio.Event()
        self.gap_since: float | None = None  # с этого момента чаты просмотрены не полностью
        self.hold_sends = self.hold_edits = 0.0  # Telegram попросил подождать до этого времени
        self.fresh: dict[int, object] = {}   # ещё не отправленное: сообщение с фото, чтобы не запрашивать снова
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
                   if only is None or rule.id in only) and (
                only is not None or
                not about_followed(self.store, msg.chat_id, msg.id, msg.message, msg.reply_to_msg_id)):
            return
        age = time.time() - msg.date.timestamp()
        if is_edit and age > 3600 and not self.store.already_seen(msg.chat_id, msg.id, None):
            return  # правка (или реакция) на старом сообщении, которое мы не присылали
        self.stats["matched"] += 1
        post = await build_post(self.reader, msg, chat, is_edit=is_edit)
        async with self.lock:  # одно сообщение за раз: дедупликация без гонок
            decision = process(self.store, post, max_age_seconds=max_age, only_search_ids=only)
        if decision:
            # объявление уже в очереди в базе: если отправка сорвётся, её повторит outbox_loop
            self.fresh[decision.find_id] = msg
            await self.deliver(decision.find_id)

    # --- очередь отправки ----------------------------------------------------
    def card_state(self, card) -> dict:
        return dict(seller_hidden=self.store.is_hidden(card.post.seller_key),
                    chat_hidden=self.store.is_chat_hidden(card.post.chat_id))

    async def card_photos(self, card) -> list[bytes]:
        if card.photos_sent or self.login_lost.is_set():
            return []
        try:
            async with asyncio.timeout(PHOTO_TIMEOUT):
                msg = self.fresh.get(card.find_id) or await self.reader.get_messages(
                    card.post.chat_id, ids=card.post.msg_id)
                return await download_photos(self.reader, msg) if msg else []
        except Exception:
            if card.attempts >= PHOTO_TRIES:
                return []  # само объявление важнее фотографий
            raise

    async def deliver(self, find_id: int) -> None:
        """Одна попытка прислать уведомление. Не вышло — остаётся в очереди."""
        store = self.store
        async with self.lock:
            card = store.card(find_id)
            if not card or card.status != "pending" or store.setting("paused") \
                    or time.time() < self.hold_sends:
                return
            state = self.card_state(card)
            if any(state.values()):
                store.forget(find_id)  # скрыли раньше, чем ушло
                self.fresh.pop(find_id, None)
                return
            try:
                photos = await self.card_photos(card)
                sent = await self.notifier.send(card, photos, lambda: store.card_photos_sent(find_id), **state)
            except TelegramRetryAfter as e:
                self.hold_sends = time.time() + e.retry_after + 1
                store.card_retry(find_id, self.hold_sends, failed=False)
                log.warning("send: Telegram asks to wait %d s", e.retry_after)
            except Exception as e:
                delay = RETRY_DELAYS[min(card.attempts, len(RETRY_DELAYS) - 1)]
                store.card_retry(find_id, time.time() + delay)
                log.warning("send failed (%s), attempt %d, retry in %d s", type(e).__name__,
                            card.attempts + 1, delay)
            else:
                store.card_sent(find_id, sent.message_id, sent.is_caption, sent.with_contact)
                self.fresh.pop(find_id, None)
                self.stats["sent"] += 1
                if self.cfg.verbose:
                    log.info("sent: %s | %s", card.post.chat_title, card.post.text[:80])

    async def refresh_card(self, find_id: int) -> None:
        """Обновить присланную карточку: перепосты, новая цена. Без звука."""
        store = self.store
        async with self.lock:
            card = store.card(find_id)
            if not card or card.status != "sent" or not card.dirty or card.message_id is None:
                return
            try:
                done = await self.notifier.edit(card, **self.card_state(card))
            except TelegramRetryAfter as e:
                self.hold_edits = time.time() + e.retry_after + 1
                log.warning("edit: Telegram asks to wait %d s", e.retry_after)
            except Exception as e:
                store.card_retry(find_id, time.time() + RETRY_DELAYS[min(card.attempts, len(RETRY_DELAYS) - 1)])
                log.warning("edit failed (%s)", type(e).__name__)
            else:
                store.card_edited(find_id, time.time(), with_contact=done.with_contact if done else True,
                                  gone=done is None)

    async def outbox(self) -> None:
        for find_id in self.store.pending_sends(time.time()):
            await self.deliver(find_id)
        for find_id in self.store.pending_edits(time.time()):
            if time.time() < self.hold_edits:
                break
            await self.refresh_card(find_id)
            await asyncio.sleep(EDIT_GAP)

    async def outbox_loop(self) -> None:
        while True:
            try:
                await self.outbox()
            except Exception:
                log.exception("outbox failed")
            await asyncio.sleep(OUTBOX_SECONDS)

    # --- «Слежу» -------------------------------------------------------------
    async def check_follows(self) -> None:
        """Открываем известные посты отслеживаемых лотов: правки доходят до нас не всегда,
        а удалённый пост иначе не заметить."""
        for lot in list(self.store.follows()):
            if self.store.setting("paused") or self.store.is_hidden(lot.post.seller_key):
                continue
            by_chat: dict[int, list[int]] = {}
            for chat_id, msg_id in self.store.lot_posts(lot.find_id):
                by_chat.setdefault(chat_id, []).append(msg_id)
            alive, unknown = 0, not by_chat
            for chat_id, ids in by_chat.items():
                if self.store.is_chat_hidden(chat_id):
                    unknown = True
                    continue
                try:
                    chat = await self.reader.get_entity(chat_id)
                    msgs = [m for m in await self.reader.get_messages(chat, ids=ids) if m]
                except LOGIN_ERRORS:
                    raise
                except Exception as e:
                    log.warning("follow check: chat is unavailable (%s)", type(e).__name__)
                    unknown = True  # вышли из чата или сбой: об удалении судить нельзя
                    continue
                alive += len(msgs)
                for m in sorted(msgs, key=lambda m: m.id):
                    await self.handle(m, chat, is_edit=True)
                await asyncio.sleep(1)
            if alive or not unknown:
                self.store.set_lot_deleted(self.store.current_find(lot.find_id), not alive)

    async def follow_loop(self) -> None:
        await asyncio.sleep(600)
        while True:
            try:
                await self.check_follows()
            except LOGIN_ERRORS:
                self.login_lost.set()
                return
            except Exception:
                log.exception("follow check failed")
            await asyncio.sleep(FOLLOW_CHECK_SECONDS)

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
    async def catch_up(self, since: float, only: set[int] | None = None, label: str = "catch-up") -> int:
        """Проходим диалоги с новыми сообщениями после since и смотрим их историю.
        only — проверять только эти поиски (для первичной проверки нового поиска).
        Возвращает, сколько чатов и сообщений обработать не удалось."""
        dialogs = read = failed = 0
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
                failed += 1
                await asyncio.sleep(e.seconds + 1)
            except LOGIN_ERRORS:
                raise
            except Exception:
                log.exception("history read failed")
                failed += 1
                continue
            read += len(batch)
            for msg in reversed(batch):
                try:
                    await self.handle(msg, dialog.entity, max_age=time.time() - since + 60, only=only)
                except Exception:
                    log.exception("catch-up message failed")
                    failed += 1
            await asyncio.sleep(0.4)  # бережём лимиты Telegram
        log.info("%s: %d chats with new messages, %d messages read", label, dialogs, read)
        return failed

    async def sweep_loop(self) -> None:
        """Telegram присылает обновления не из всех каналов (особенно больших и неактивных),
        поэтому кроме живого потока периодически проходим чаты с новыми сообщениями."""
        last, tries = time.time(), 0
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            start = time.time()
            try:
                failed = await self.catch_up(last - 60, label="sweep")
            except LOGIN_ERRORS:
                self.gap_since = last - 60
                self.login_lost.set()
                return
            except Exception:
                log.exception("sweep failed")
                self.gap_since = last - 60
                continue
            if failed and tries < SWEEP_RETRIES:
                tries += 1
                self.gap_since = last - 60  # в следующий раз пройдём этот отрезок ещё раз
                continue
            last, tries, self.gap_since = start, 0, None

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

    def save_covered(self) -> None:
        """С запасом на один проход: часть чатов видна только ему, а не живому потоку.
        Повторное чтение ничего не пришлёт дважды."""
        self.store.set(COVERED_KEY, self.gap_since or time.time() - SWEEP_SECONDS - 60)

    async def keep_covered(self) -> None:
        while True:
            self.save_covered()
            await asyncio.sleep(60)

    # --- жизненный цикл ----------------------------------------------------
    async def login_ok(self) -> bool:
        """is_user_authorized() не годится: любой сбой Telegram он считает потерей входа."""
        try:
            await self.reader.connect()
            await self.reader(GetStateRequest())
            return True
        except LOGIN_ERRORS as e:
            log.error("reader is logged out: %s", type(e).__name__)
            return False

    async def tell_login_lost(self) -> None:
        """Сказать один раз, а не после каждого перезапуска. Нет связи — повторяем, пока не дойдёт."""
        while not self.store.get(LOST_KEY):
            try:
                await self.notifier.alert(LOGIN_LOST)
                self.store.set(LOST_KEY, True)
            except Exception as e:
                log.warning("login alert failed (%s)", type(e).__name__)
                await asyncio.sleep(60)

    async def work(self, started: float) -> None:
        if self.cfg.run_seconds > 0:
            await asyncio.sleep(max(0, self.cfg.run_seconds - (time.time() - started)))
        else:
            await self.reader.run_until_disconnected()

    async def read(self, started: float) -> None:
        """Слушать чаты, пока не кончится время работы или связь. Потерян вход — ставит login_lost."""
        covered = self.store.get(COVERED_KEY)
        self.reader.add_event_handler(self.on_new, events.NewMessage())
        self.reader.add_event_handler(self.on_edit, events.MessageEdited())
        tasks: list[asyncio.Task] = []
        try:
            if covered:
                self.gap_since = max(covered, started - self.cfg.max_catchup_hours * 3600)
                await self.catch_up(self.gap_since)
                self.gap_since = None
            else:
                log.info("first run: catch-up skipped, only new messages from now on")
            tasks = [asyncio.create_task(c) for c in (
                self.work(started), self.login_lost.wait(), self.keep_covered(), self.backfill_loop(),
                self.sweep_loop(), self.maintenance_loop(), self.follow_loop())]
            await asyncio.wait(tasks[:2], return_when=asyncio.FIRST_COMPLETED)
            if tasks[0].done():
                tasks[0].result()
        except LOGIN_ERRORS as e:
            log.error("reader is logged out: %s", type(e).__name__)
            self.login_lost.set()
        finally:
            for t in tasks:
                t.cancel()
            self.save_covered()

    async def run(self) -> None:
        cfg, store = self.cfg, self.store
        started = time.time()
        if await self.login_ok():
            me = await self.reader.get_me()
            owner_id = cfg.owner_id or me.id
            store.set(OWNER_KEY, owner_id)
            store.set(LOST_KEY, False)
            self.skip_chat_ids = {me.id}
        else:
            self.login_lost.set()
            owner_id = cfg.owner_id or store.get(OWNER_KEY)
            if not owner_id:
                raise SystemExit("TG_SESSION недействительна: войди заново через python -m lotmon login")
        self.skip_chat_ids.add((await self.bot.get_me()).id)
        self.notifier = Notifier(self.bot, owner_id)

        dp = Dispatcher()
        dp.include_router(build_router(store, owner_id))
        await self.bot.set_my_commands([
            BotCommand(command="menu", description="Меню"),
            BotCommand(command="check", description="Проверить текст на поиски"),
            BotCommand(command="help", description="Как писать шаблоны"),
        ])
        polling = asyncio.create_task(dp.start_polling(self.bot, handle_signals=False))
        outbox = asyncio.create_task(self.outbox_loop())
        try:
            if not self.login_lost.is_set():
                await self.read(started)
            if self.login_lost.is_set():
                await self.tell_login_lost()
                if cfg.run_seconds > 0:
                    raise SystemExit("TG_SESSION недействительна")
                # не выходим: Docker перезапускал бы нас по кругу, а меню и история ещё полезны
                await polling
        finally:
            outbox.cancel()
            try:
                await dp.stop_polling()
            except RuntimeError:
                polling.cancel()
            await asyncio.gather(polling, outbox, return_exceptions=True)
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

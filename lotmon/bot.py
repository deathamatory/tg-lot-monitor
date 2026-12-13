"""Меню бота на кнопках: поиски, шаблоны, исключения, пауза, история, скрытые продавцы.

Бот отвечает только владельцу (тому, чей аккаунт читает чаты). Состояние диалога
(«жду название», «жду шаблоны») хранится в БД, поэтому переживает перезапуск."""

from __future__ import annotations

import time
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import settings as S
from .matcher import PatternError, parse_pattern
from .storage import Store

HELP = """<b>Как писать шаблоны</b>
Без учёта регистра, «ё» = «е». Один шаблон на строку.

<code>rtx 30*</code> — маска: слова по порядку, пробелы необязательны, <code>*</code> — любые буквы и цифры. Найдёт RTX3060, rtx 3080 ti, 3070ти.
<code>pixel 1?</code> — <code>?</code> — один любой символ.
<code>квартира + ваке</code> — все части в любом порядке.
<code>/regex/</code> — регулярное выражение.

Поиск срабатывает, если подошёл хоть один шаблон и ни одно исключение.
Проверить: <code>/check текст объявления</code>"""

AWAIT = "await"


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows if row])


def main_menu(store: Store) -> tuple[str, InlineKeyboardMarkup]:
    searches = store.searches()
    on = sum(s.enabled for s in searches)
    paused = store.setting("paused")
    text = (f"<b>Монитор объявлений</b>\nПоисков: {len(searches)}, включено: {on}"
            + ("\n⏸ <b>На паузе</b>" if paused else ""))
    return text, kb(
        [("🔎 Мои поиски", "sl"), ("➕ Новый поиск", "na")],
        [("▶️ Возобновить" if paused else "⏸ Пауза", "ps"), ("🕘 История", "h:0")],
        [("🙈 Скрытые продавцы", "hl"), ("⚙️ Настройки", "set")],
        [("❓ Шаблоны", "help")],
    )


def search_view(store: Store, sid: int) -> tuple[str, InlineKeyboardMarkup]:
    s = store.search(sid)
    if not s:
        return "Поиск удалён.", kb([("« Поиски", "sl")])
    inc = "\n".join(f"• <code>{escape(p)}</code>" for p in s.include) or "—"
    exc = "\n".join(f"• <code>{escape(p)}</code>" for p in s.exclude) or "—"
    text = (f"<b>{escape(s.name)}</b> {'✅ включён' if s.enabled else '⛔ выключен'}\n\n"
            f"Шаблоны:\n{inc}\n\nИсключения:\n{exc}")
    return text, kb(
        [("⛔ Выключить" if s.enabled else "✅ Включить", f"st:{sid}"), ("✏️ Название", f"sr:{sid}")],
        [("🔤 Шаблоны", f"sp:{sid}:i"), ("🚫 Исключения", f"sp:{sid}:e")],
        [("⚙️ Настройки поиска", f"sg:{sid}")],
        [("🗑 Удалить", f"sd:{sid}"), ("« Поиски", "sl")],
    )


# --- настройки: экраны строятся по реестру settings.py ------------------------
def setting_rows(specs: list[S.Setting], value_of, prefix: str) -> tuple[list[str], list]:
    """Строки текста «Название: значение» и кнопки. callback: <prefix><key>:<t | номер варианта>."""
    lines, rows = [], []
    for spec in specs:
        value = value_of(spec.key)
        lines.append(f"{escape(spec.title)}: <b>{escape(spec.label(value))}</b>"
                     + (f"\n<i>{escape(spec.hint)}</i>" if spec.hint else ""))
        if spec.is_bool:
            rows.append([(("✅ " if value else "⬜ ") + spec.title, f"{prefix}{spec.key}:t")])
        else:
            rows.append([(("• " if v == value else "") + label, f"{prefix}{spec.key}:{i}")
                         for i, (v, label) in enumerate(spec.choices)])
    return lines, rows


def apply_setting(spec: S.Setting, current, arg: str):
    """Новое значение по нажатой кнопке."""
    if spec.is_bool:
        return not current
    return spec.choices[int(arg)][0]


def search_settings_view(store: Store, sid: int) -> tuple[str, InlineKeyboardMarkup]:
    s = store.search(sid)
    if not s:
        return "Поиск удалён.", kb([("« Поиски", "sl")])
    lines, rows = setting_rows(S.of_scope(S.SEARCH, menu_only=True),
                               lambda key: store.search_setting(sid, key), f"ss:{sid}:")
    text = f"<b>Настройки: {escape(s.name)}</b>\n\n" + "\n\n".join(lines)
    return text, kb(*rows, [("🔁 Проверить прошлые сейчас", f"sb:{sid}")], [("« Назад", f"so:{sid}")])


def patterns_view(store: Store, sid: int, kind: str) -> tuple[str, InlineKeyboardMarkup]:
    full = "include" if kind == "i" else "exclude"
    title = "Шаблоны" if kind == "i" else "Исключения"
    items = store.patterns(sid, full)
    rows = [[(f"❌ {t[:40]}", f"pd:{pid}:{sid}:{kind}")] for pid, t in items]
    rows.append([("➕ Добавить", f"pa:{sid}:{kind}"), ("« Назад", f"so:{sid}")])
    text = f"<b>{title}</b>\nНажми на строку, чтобы удалить." if items else f"<b>{title}</b>\nПока пусто."
    return text, kb(*rows)


def history_view(store: Store, offset: int) -> tuple[str, InlineKeyboardMarkup]:
    page = 10
    finds = store.history(limit=page + 1, offset=offset)
    if not finds:
        return "Находок пока нет.", kb([("« Меню", "m")])
    lines = []
    for f in finds[:page]:
        when = time.strftime("%d.%m %H:%M", time.gmtime(f.created))
        price = f" — {escape(str(f.price))}" if f.price else ""
        mark = "📉 " if f.kind == "price_drop" else ("🙅 " if f.status == "hidden" else "")
        name = escape(f.search_name or "")
        where = escape(f.chat_title or "")
        link = f" <a href=\"{escape(f.link)}\">→</a>" if f.link else ""
        lines.append(f"{mark}{when} UTC · <b>{name}</b>{price}\n{where}{link}")
    nav = []
    if offset:
        nav.append(("« Новее", f"h:{max(0, offset - page)}"))
    if len(finds) > page:
        nav.append(("Старее »", f"h:{offset + page}"))
    return "\n\n".join(lines), kb(nav, [("« Меню", "m")])


def hidden_view(store: Store) -> tuple[str, InlineKeyboardMarkup]:
    sellers = store.hidden_sellers()
    if not sellers:
        return "Скрытых продавцов нет.", kb([("« Меню", "m")])
    rows = [[(f"↩️ {label[:40]}", f"hu:{rowid}")] for rowid, label in sellers[:30]]
    rows.append([("« Меню", "m")])
    return "<b>Скрытые продавцы</b>\nНажми, чтобы вернуть.", kb(*rows)


def settings_view(store: Store) -> tuple[str, InlineKeyboardMarkup]:
    lines, rows = setting_rows(S.of_scope(S.GLOBAL, menu_only=True), store.setting, "g:")
    return "<b>Настройки</b>\n\n" + "\n\n".join(lines), kb(*rows, [("« Меню", "m")])


def check_patterns(lines: list[str]) -> tuple[list[str], list[str]]:
    good, bad = [], []
    for line in lines:
        try:
            parse_pattern(line)
            good.append(line)
        except PatternError as e:
            bad.append(f"{line}: {e}")
    return good, bad


def split_lines(text: str) -> list[str]:
    return [x.strip() for x in (text or "").splitlines() if x.strip()]


async def show(target, text: str, markup: InlineKeyboardMarkup) -> None:
    """Обновить меню на месте, если это нажатие кнопки, иначе прислать новое."""
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, reply_markup=markup, parse_mode="HTML",
                                           disable_web_page_preview=True)
        except TelegramBadRequest:
            pass  # «message is not modified» и т.п.
        await target.answer()
    else:
        await target.answer(text, reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)


def build_router(store: Store, owner_id: int) -> Router:
    r = Router()
    r.message.filter(F.from_user.id == owner_id)
    r.callback_query.filter(F.from_user.id == owner_id)

    @r.message(Command("start", "menu"))
    async def cmd_menu(m: Message):
        store.set(AWAIT, None)
        await show(m, *main_menu(store))

    @r.message(Command("help"))
    async def cmd_help(m: Message):
        await m.answer(HELP, parse_mode="HTML")

    @r.message(Command("check"))
    async def cmd_check(m: Message, command: CommandObject):
        text = command.args or ""
        if not text:
            await m.answer("Пришли: <code>/check текст объявления</code>", parse_mode="HTML")
            return
        hits = [s.name for s in store.searches() if s.rule().matches(text)]
        await m.answer("Подходит под: " + ", ".join(hits) if hits else "Ни один поиск не подходит.")

    @r.callback_query(F.data == "m")
    async def cb_menu(c: CallbackQuery):
        store.set(AWAIT, None)
        await show(c, *main_menu(store))

    @r.callback_query(F.data == "help")
    async def cb_help(c: CallbackQuery):
        await show(c, HELP, kb([("« Меню", "m")]))

    @r.callback_query(F.data == "sl")
    async def cb_list(c: CallbackQuery):
        store.set(AWAIT, None)
        rows = [[(("✅ " if s.enabled else "⛔ ") + s.name[:40], f"so:{s.id}")] for s in store.searches()]
        rows.append([("➕ Новый поиск", "na"), ("« Меню", "m")])
        text = "<b>Мои поиски</b>" if len(rows) > 1 else "Поисков пока нет."
        await show(c, text, kb(*rows))

    @r.callback_query(F.data.startswith("so:"))
    async def cb_open(c: CallbackQuery):
        store.set(AWAIT, None)
        await show(c, *search_view(store, int(c.data[3:])))

    @r.callback_query(F.data.startswith("st:"))
    async def cb_toggle(c: CallbackQuery):
        sid = int(c.data[3:])
        s = store.search(sid)
        if s:
            store.set_enabled(sid, not s.enabled)
        await show(c, *search_view(store, sid))

    @r.callback_query(F.data.startswith("sp:"))
    async def cb_patterns(c: CallbackQuery):
        _, sid, kind = c.data.split(":")
        store.set(AWAIT, None)
        await show(c, *patterns_view(store, int(sid), kind))

    @r.callback_query(F.data.startswith("pd:"))
    async def cb_pattern_delete(c: CallbackQuery):
        _, pid, sid, kind = c.data.split(":")
        store.remove_pattern(int(pid))
        await show(c, *patterns_view(store, int(sid), kind))

    @r.callback_query(F.data.startswith("pa:"))
    async def cb_pattern_add(c: CallbackQuery):
        _, sid, kind = c.data.split(":")
        store.set(AWAIT, {"action": "add_pattern", "sid": int(sid), "kind": kind})
        what = "шаблоны" if kind == "i" else "слова-исключения"
        await show(c, f"Пришли {what}, по одному на строку.", kb([("Отмена", f"sp:{sid}:{kind}")]))

    @r.callback_query(F.data.startswith("sr:"))
    async def cb_rename(c: CallbackQuery):
        sid = int(c.data[3:])
        store.set(AWAIT, {"action": "rename", "sid": sid})
        await show(c, "Пришли новое название.", kb([("Отмена", f"so:{sid}")]))

    @r.callback_query(F.data.startswith("sd:"))
    async def cb_delete(c: CallbackQuery):
        sid = int(c.data[3:])
        s = store.search(sid)
        name = escape(s.name) if s else ""
        await show(c, f"Удалить поиск «{name}»?", kb([("🗑 Да, удалить", f"sdy:{sid}"), ("Нет", f"so:{sid}")]))

    @r.callback_query(F.data.startswith("sdy:"))
    async def cb_delete_yes(c: CallbackQuery):
        store.delete_search(int(c.data[4:]))
        await cb_list(c)

    @r.callback_query(F.data == "na")
    async def cb_new(c: CallbackQuery):
        store.set(AWAIT, {"action": "new_name"})
        await show(c, "Как назвать поиск? Например: <i>Видеокарты RTX</i>", kb([("Отмена", "m")]))

    @r.callback_query(F.data == "skip")
    async def cb_skip(c: CallbackQuery):
        state = store.get(AWAIT) or {}
        store.set(AWAIT, None)
        if state.get("action") == "new_excl":
            await show(c, *search_view(store, state["sid"]))
        else:
            await show(c, *main_menu(store))

    @r.callback_query(F.data == "ps")
    async def cb_pause(c: CallbackQuery):
        store.set_setting("paused", not store.setting("paused"))
        await show(c, *main_menu(store))

    @r.callback_query(F.data.startswith("h:"))
    async def cb_history(c: CallbackQuery):
        await show(c, *history_view(store, int(c.data[2:])))

    @r.callback_query(F.data == "hl")
    async def cb_hidden(c: CallbackQuery):
        await show(c, *hidden_view(store))

    @r.callback_query(F.data.startswith("hu:"))
    async def cb_unhide(c: CallbackQuery):
        store.unhide_seller_by_rowid(int(c.data[3:]))
        await show(c, *hidden_view(store))

    @r.callback_query(F.data == "set")
    async def cb_settings(c: CallbackQuery):
        await show(c, *settings_view(store))

    @r.callback_query(F.data.startswith("g:"))
    async def cb_set_global(c: CallbackQuery):
        _, key, arg = c.data.split(":")
        spec = S.get(key)
        store.set_setting(key, apply_setting(spec, store.setting(key), arg))
        await show(c, *settings_view(store))

    @r.callback_query(F.data.startswith("sg:"))
    async def cb_search_settings(c: CallbackQuery):
        await show(c, *search_settings_view(store, int(c.data[3:])))

    @r.callback_query(F.data.startswith("ss:"))
    async def cb_set_search(c: CallbackQuery):
        _, sid, key, arg = c.data.split(":")
        sid, spec = int(sid), S.get(key)
        if store.search(sid):
            store.set_search_setting(sid, key, apply_setting(spec, store.search_setting(sid, key), arg))
        await show(c, *search_settings_view(store, sid))

    @r.callback_query(F.data.startswith("sb:"))
    async def cb_backfill_again(c: CallbackQuery):
        sid = int(c.data[3:])
        if store.search_setting(sid, "backfill_hours") == 0:
            await c.answer("Сначала выбери срок проверки", show_alert=True)
            return
        store.mark_backfilled([sid], done=False)
        await c.answer("Проверю прошлые объявления в ближайшую минуту. Уже присланные не повторятся.",
                       show_alert=True)

    # --- кнопки под уведомлением -----------------------------------------
    def notif_kb(c: CallbackQuery, find_id: int, hidden: bool) -> InlineKeyboardMarkup:
        """Оставляем ссылки, меняем первую строку."""
        old = c.message.reply_markup.inline_keyboard if c.message.reply_markup else []
        links = [row for row in old if all(b.url for b in row)]
        first = ([InlineKeyboardButton(text="↩️ Вернуть продавца", callback_data=f"hx:{find_id}")]
                 if hidden else
                 [InlineKeyboardButton(text="🙅 Не интересно", callback_data=f"ni:{find_id}"),
                  InlineKeyboardButton(text="🙈 Скрыть продавца", callback_data=f"hs:{find_id}")])
        return InlineKeyboardMarkup(inline_keyboard=[first, *links])

    @r.callback_query(F.data.startswith("ni:"))
    async def cb_not_interesting(c: CallbackQuery):
        store.set_find_status(int(c.data[3:]), "hidden")
        try:
            await c.message.delete()
            await c.answer("Убрал")
        except TelegramBadRequest:
            await c.answer("Отметил как неинтересное")

    @r.callback_query(F.data.startswith("hs:"))
    async def cb_hide_seller(c: CallbackQuery):
        fid = int(c.data[3:])
        f = store.find(fid)
        if not f or not f.seller_key:
            await c.answer("Не знаю, кто продавец", show_alert=True)
            return
        store.hide_seller(f.seller_key, f.seller_label or f.chat_title)
        try:
            await c.message.edit_reply_markup(reply_markup=notif_kb(c, fid, hidden=True))
        except TelegramBadRequest:
            pass
        await c.answer("Продавец скрыт")

    @r.callback_query(F.data.startswith("hx:"))
    async def cb_unhide_from_notification(c: CallbackQuery):
        fid = int(c.data[3:])
        f = store.find(fid)
        if f and f.seller_key:
            store.unhide_seller(f.seller_key)
        try:
            await c.message.edit_reply_markup(reply_markup=notif_kb(c, fid, hidden=False))
        except TelegramBadRequest:
            pass
        await c.answer("Продавец снова виден")

    # --- ввод текста по шагам --------------------------------------------
    @r.message(F.text)
    async def on_text(m: Message):
        state = store.get(AWAIT) or {}
        action = state.get("action")
        if action == "new_name":
            store.set(AWAIT, {"action": "new_patterns", "name": m.text.strip()[:80]})
            await m.answer("Теперь шаблоны, по одному на строку. Например:\n<code>rtx 30*\nrtx 40*\nrtx 50*</code>\n\n"
                           "Подробнее про синтаксис: /help", parse_mode="HTML")
        elif action in ("new_patterns", "add_pattern"):
            good, bad = check_patterns(split_lines(m.text))
            if bad:
                await m.answer("Не понял:\n" + "\n".join(escape(b) for b in bad) + "\n\nПришли ещё раз.",
                               parse_mode="HTML")
                return
            if action == "new_patterns":
                sid = store.add_search(state["name"], good)
                store.set(AWAIT, {"action": "new_excl", "sid": sid})
                await m.answer("Слова-исключения, по одному на строку (например <code>куплю</code>, "
                               "<code>ремонт*</code>, <code>на запчасти</code>)?", parse_mode="HTML",
                               reply_markup=kb([("Без исключений", "skip")]))
            else:
                kind = "include" if state["kind"] == "i" else "exclude"
                for p in good:
                    store.add_pattern(state["sid"], kind, p)
                store.set(AWAIT, None)
                await show(m, *patterns_view(store, state["sid"], state["kind"]))
        elif action == "new_excl":
            good, bad = check_patterns(split_lines(m.text))
            if bad:
                await m.answer("Не понял:\n" + "\n".join(escape(b) for b in bad) + "\n\nПришли ещё раз.",
                               parse_mode="HTML")
                return
            for p in good:
                store.add_pattern(state["sid"], "exclude", p)
            store.set(AWAIT, None)
            await m.answer("Готово, поиск включён.")
            await show(m, *search_view(store, state["sid"]))
        elif action == "rename":
            store.rename_search(state["sid"], m.text.strip()[:80])
            store.set(AWAIT, None)
            await show(m, *search_view(store, state["sid"]))
        else:
            await show(m, *main_menu(store))

    return r


"""Почему объявление не пришло. Только чтение: база открывается в режиме read-only.

На сервере, из папки tg-lot-monitor:
    sudo docker compose exec -T lotmon python - <username_чата> <id_сообщения> < scripts/why_missed.py
Например: ... python - doskabatumi 965676 < scripts/why_missed.py
"""
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, "/app")
from lotmon.dedup import PastFind, judge  # noqa: E402
from lotmon.price import Price  # noqa: E402

CHAT = sys.argv[1].lstrip("@") if len(sys.argv) > 1 else ""
MSG = int(sys.argv[2]) if len(sys.argv) > 2 else 0
NEAR = 15  # соседние сообщения (альбом)

db = sqlite3.connect("file:" + os.environ.get("DB_PATH", "/data/lotmon.sqlite") + "?mode=ro", uri=True)
db.row_factory = sqlite3.Row


def q(sql, *args):
    return db.execute(sql, args).fetchall()


def ts(t):
    return time.strftime("%d.%m %H:%M:%S UTC", time.gmtime(t)) if t else "-"


def price(r):
    return Price(r["price_amount"], r["price_currency"]) if r["price_amount"] else None


print(f"Сейчас {ts(time.time())}. Чат {CHAT}, сообщение {MSG}")

print("\n== Поиски")
for s in q("SELECT id, name, enabled FROM searches ORDER BY id"):
    print(f"  #{s['id']} {s['name']!r}: {'включён' if s['enabled'] else 'ВЫКЛЮЧЕН'}")

print("\n== Настройки")
for r in q("SELECT key, value FROM settings"):
    print(f"  {r['key']} = {r['value']}")
for r in q("SELECT key, value FROM kv WHERE key IN ('covered_until', 'last_vacuum')"):
    try:
        print(f"  {r['key']} = {ts(float(json.loads(r['value'])))}")
    except (TypeError, ValueError):
        print(f"  {r['key']} = {r['value']}")

chat_ids = sorted({r["chat_id"] for r in q("SELECT DISTINCT chat_id FROM history WHERE link LIKE ?",
                                           f"%t.me/{CHAT}/%")})
print(f"\n== Чат: id по истории {chat_ids or 'неизвестен (из него ещё ничего не присылалось)'}")
n = q("SELECT COUNT(*) c, MAX(created) m FROM history WHERE link LIKE ?", f"%t.me/{CHAT}/%")[0]
print(f"  находок из этого чата в истории: {n['c']}, последняя {ts(n['m'])}")
for r in q("SELECT chat_id, title, created FROM hidden_chats"):
    mark = "   <== ЭТОТ ЧАТ СКРЫТ" if r["chat_id"] in chat_ids else ""
    print(f"  скрытый чат: {r['chat_id']} {r['title']} с {ts(r['created'])}{mark}")

print(f"\n== Сообщение {MSG} и соседние ±{NEAR} (альбом)")
lo, hi = MSG - NEAR, MSG + NEAR
cond = f"AND chat_id IN ({','.join(map(str, chat_ids))})" if chat_ids else ""
hist = q(f"SELECT * FROM history WHERE msg_id BETWEEN ? AND ? {cond} ORDER BY msg_id", lo, hi)
fps = q(f"SELECT * FROM fingerprints WHERE msg_id BETWEEN ? AND ? {cond} ORDER BY msg_id", lo, hi)
for h in hist:
    print(f"  ИСТОРИЯ: msg {h['msg_id']} поиск {h['search_name']!r} статус {h['status']} вид {h['kind']}"
          f" записано {ts(h['created'])} {h['link']}")
if not hist:
    print("  в истории нет: уведомление не отправлялось")
for f in fps:
    print(f"  ОТПЕЧАТОК: msg {f['msg_id']} альбом {f['grouped_id']} продавец {f['seller_key']}"
          f" цена {price(f)} записан {ts(f['created'])}")
if not fps:
    print("  отпечатка нет: поиск по этому сообщению не срабатывал или продавец скрыт,"
          " либо сообщение вообще не было прочитано")

sellers = {f["seller_key"] for f in fps if f["seller_key"]}
for f in fps:
    if q("SELECT 1 FROM history WHERE chat_id=? AND msg_id=?", f["chat_id"], f["msg_id"]):
        continue
    past = [PastFind(r["seller_key"], frozenset(json.loads(r["tokens"])), price(r))
            for r in q("SELECT * FROM fingerprints WHERE created < ? AND created >= ?",
                       f["created"], f["created"] - 90 * 86400)]
    v = judge(f["seller_key"], frozenset(json.loads(f["tokens"])), price(f), past)
    print(f"  msg {f['msg_id']}: решение по дублям = {v.kind}, прошлая цена {v.old_price}")

print("\n== Скрытые продавцы")
for r in q("SELECT key, label, created FROM hidden_sellers ORDER BY created"):
    mark = "   <== ПРОДАВЕЦ ЭТОГО ОБЪЯВЛЕНИЯ" if r["key"] in sellers else ""
    print(f"  {r['key']} | {r['label']} | с {ts(r['created'])}{mark}")

for s in sorted(sellers):
    print(f"\n== Все объявления продавца {s}")
    for r in q("SELECT chat_id, msg_id, price_amount, price_currency, created FROM fingerprints "
               "WHERE seller_key=? ORDER BY created", s):
        h = q("SELECT status, link, created FROM history WHERE chat_id=? AND msg_id=?", r["chat_id"], r["msg_id"])
        sent = (f"прислано {ts(h[0]['created'])}, статус {h[0]['status']}, {h[0]['link']}"
                if h else "не присылалось")
        print(f"  msg {r['msg_id']} цена {price(r)} от {ts(r['created'])}: {sent}")

print("\n== Последние 10 присланных (любые чаты)")
for h in q("SELECT msg_id, search_name, chat_title, status, created FROM history ORDER BY created DESC LIMIT 10"):
    print(f"  {ts(h['created'])} {h['chat_title']} msg {h['msg_id']} {h['search_name']!r} {h['status']}")
print("\nГотово, база не менялась.")

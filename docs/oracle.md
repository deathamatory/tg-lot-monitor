# Переезд на Oracle Cloud Always Free

Бот будет работать круглосуточно и присылать находки сразу. Всё делается из браузера телефона, отдельный SSH-клиент не нужен.

Главное правило: **одновременно работает только одна копия бота.** Сначала выключаем GitHub (шаг 6), потом запускаем сервер.

## 1. Регистрация

1. Открой https://www.oracle.com/cloud/free/ → **Start for free**.
2. **Home Region** выбери ближайший (например, Frankfurt или Stockholm). Поменять его потом нельзя.
3. Карта нужна только для проверки. За ресурсы с пометкой **Always Free** деньги не списываются.

## 2. Ключ для входа на сервер

В консоли Oracle нажми значок **>_** (Cloud Shell) вверху справа и выполни:

```
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519 && cat ~/.ssh/id_ed25519.pub
```

Скопируй строку, которая начинается с `ssh-ed25519`.

## 3. Виртуалка

**Menu → Compute → Instances → Create instance**:

- **Image:** Canonical Ubuntu 24.04.
- **Shape:** Ampere → `VM.Standard.A1.Flex`, 1 OCPU, 6 GB.
  Если пишет *Out of capacity*: смени **Availability domain**, или попробуй позже, или возьми `VM.Standard.E2.1.Micro` (тоже бесплатная, 1 GB, боту хватит).
- **Networking:** оставь *Assign a public IPv4 address* включённым.
- **Add SSH keys → Paste public keys:** вставь строку из шага 2.
- **Create.** Когда статус станет *Running*, скопируй **Public IP address**.

## 4. Подключиться

В том же Cloud Shell:

```
ssh ubuntu@АДРЕС
```

На вопрос `Are you sure...` ответь `yes`.

## 5. Установить и собрать

```
curl -fsSL https://get.docker.com | sudo sh
git clone https://github.com/deathamatory/tg-lot-monitor && cd tg-lot-monitor
cp .env.example .env && nano .env
```

В `.env` впиши `TG_API_ID`, `TG_API_HASH`, `TG_SESSION`, `BOT_TOKEN`, `DB_KEY`. Значения лежат у тебя в Telegram в **Избранном** (их туда прислал вход) и в секретах репозитория. Никому их не отправляй. Сохранить: `Ctrl+O`, `Enter`, выйти: `Ctrl+X`.

```
sudo docker compose build
```

## 6. Выключить GitHub

1. GitHub → репозиторий → **Settings → Secrets and variables → Actions → Variables** → `LOTMON` поменяй на `off`.
2. **Actions → monitor:** запуск, который ждёт (*Waiting*), отмени (**Cancel workflow**).
3. Если какой-то запуск идёт прямо сейчас (*In progress*), дождись, пока он закончится сам (до 10 минут). Он сохранит базу.

## 7. Перенести базу

```
./scripts/fetch-state.sh
```

Переносит поиски, настройки, историю и скрытых продавцов. В конце пишет `База перенесена`.

## 8. Запустить

```
sudo docker compose up -d
sudo docker compose logs -f
```

Через минуту в логе должны быть строки `catch-up:` и `db:`. Выйти из лога: `Ctrl+C` (бот продолжит работать). Напиши боту `/menu`: должен ответить сразу.

## Потом пригодится

- **Обновить бота:** `cd tg-lot-monitor && git pull && sudo docker compose up -d --build`
- **Посмотреть лог:** `sudo docker compose logs --tail 50`
- **Перезапустить:** `sudo docker compose restart`
- После перезагрузки сервера бот стартует сам.
- **Простой сервера.** Oracle может остановить бесплатную виртуалку, если она неделю почти не нагружена, а наш бот нагружает её мало. Тогда в **Instances** нажми **Start**: бот поднимется сам. Чтобы такого не было совсем, аккаунт можно перевести в *Pay As You Go*: бесплатные ресурсы останутся бесплатными, но это привязка карты к оплате, решать тебе.
- **Если потерян `TG_SESSION`:** `sudo docker compose run --rm lotmon python -m lotmon login`, новое значение впиши в `.env`.
- **Если потерян `DB_KEY`:** базу с GitHub не расшифровать, просто пропусти шаг 7 и заведи поиски заново в боте.
- **Вернуться на GitHub:** `sudo docker compose down`, затем `LOTMON` = `on` и запусти *monitor* вручную. Базу с сервера GitHub не подхватит.
